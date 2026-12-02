from __future__ import annotations

import hmac
import threading
import time
import zlib
from collections import deque
from io import BytesIO
from pathlib import Path
from typing import Callable
from urllib.parse import urlparse

import qrcode
from flask import Flask, Response, jsonify, render_template, request
from serial.tools import list_ports
from werkzeug.utils import secure_filename

from paths import resource_dir, user_data_dir
from updater import UpdateBusy, UpdateError, UpdateManager
from version import __version__
from waveshare_can import CanFrame, WaveshareCANA


RESOURCE_DIR = resource_dir()
UPLOAD_DIR = user_data_dir() / "uploads"
UPLOAD_DIR.mkdir(parents=True, exist_ok=True)


def purge_stale_uploads() -> None:
    """Firmware copies are temporary; remove any left by a previous session."""
    for leftover in UPLOAD_DIR.glob("*"):
        if leftover.is_file():
            leftover.unlink(missing_ok=True)


purge_stale_uploads()

# PIC32AK bootloader CAN protocol, defined in src/middleware/boot.[ch].
BOOT_CAN_ID_HOST = 0x0B0
BOOT_CAN_ID_CLIENT = 0x0B1
CAN_READ, CAN_WRITE, CAN_COMPARE = 0x01, 0x02, 0x03
CAN_SUCCESS = 0x01
CAN_OPERATION_SHIFT, CAN_STATUS_SHIFT = 5, 3
CMD_PIC_ID, CMD_METADATA, CMD_STATUS = 0x01, 0x02, 0x03
CMD_APP_SIZE, CMD_JUMP, CMD_APP_ERASE, CMD_APP_CHUNK, CMD_APP_CRC = 0x04, 0x05, 0x06, 0x07, 0x08
CMD_STAY_IN_BOOT = 0x09
SUB_MAC_WORDS = (0x01, 0x02, 0x03, 0x04)
SUB_DEVICE_ID = 0x05
SUB_BOOT_JUMP, SUB_APP_JUMP = 0x01, 0x02
DEVICE_UPLOAD_PROFILES = {
    # The firmware data transfer is shared: 1 KiB chunks composed of 256 four-byte CAN frames.
    # PIC32MK enters its application before sending a final APP_JUMP acknowledgement.
    0x08B02053: {"name": "PIC32MK1024MCM064", "family": "PIC32MK", "app_jump_ack": False},
    0x08B05053: {"name": "PIC32MK0512MCM064", "family": "PIC32MK", "app_jump_ack": False},
    # The PIC32AK loader acknowledges APP_JUMP immediately before it enters the application.
    0x00009DA3: {"name": "PIC32AK1216GC41064", "family": "PIC32AK", "app_jump_ack": True},
}
DEVICE_NAMES = {device_id: profile["name"] for device_id, profile in DEVICE_UPLOAD_PROFILES.items()}
MODE_NAMES = {0x01: "Bootloader", 0x02: "Application", 0x03: "Unknown"}
CHUNK_SIZE, FRAME_PAYLOAD_SIZE, MAX_REQUEST_ATTEMPTS = 1024, 4, 5
FORCE_PROBE_ATTEMPTS = 1000
METADATA_CHUNK_SIZE = 4
MCU_ID_LENGTH = 34
PART_NUMBER_LENGTH = 7
MODEL_NUMBER_LENGTH = 11
APPLICATION_VERSION_LENGTH = 5
FIRMWARE_IDENTIFIER_LENGTH = PART_NUMBER_LENGTH + MODEL_NUMBER_LENGTH + 4 + APPLICATION_VERSION_LENGTH
APPLICATION_SIZE_LENGTH = 4
BOOT_VERSION_LENGTH = 5
# The controller reserves the final Firmware-ID byte (stayInBootFlag) for
# internal use, so the uploader receives and displays the other 36 bytes.
FIRMWARE_ID_LENGTH = 37
METADATA_TRANSMITTED_LENGTH = MCU_ID_LENGTH + FIRMWARE_ID_LENGTH - 1
METADATA_CHUNK_COUNT = (METADATA_TRANSMITTED_LENGTH + METADATA_CHUNK_SIZE - 1) // METADATA_CHUNK_SIZE
MCU_ID_WRITE_CHUNK_COUNT = (MCU_ID_LENGTH + FRAME_PAYLOAD_SIZE - 1) // FRAME_PAYLOAD_SIZE
PROTECTED_ACTION_PASSWORD = "apt"
MCU_ID_FIELD_LENGTHS = {
    "brand_name": 3,
    "model_type": 4,
    "version_code": 4,
    "application_type": 7,
    "ems": 2,
    "year_month": 4,
    "batch_number": 4,
    "sequence_number": 6,
}
PART_NUMBER_FIELDS = ("brand_name", "model_type")
MODEL_NUMBER_FIELDS = ("version_code", "application_type")
SERIAL_NUMBER_FIELDS = ("ems", "year_month", "batch_number", "sequence_number")
EXPECTED_STAY_IN_BOOT_REPLY = bytes([CMD_STAY_IN_BOOT, 0, 0, CAN_SUCCESS << CAN_STATUS_SHIFT, 0, 0, 0, 0])

app = Flask(
    __name__,
    template_folder=str(RESOURCE_DIR / "templates"),
    static_folder=str(RESOURCE_DIR / "static"),
)
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024  # The controller application area is below 1 MiB.


def blank_controller() -> dict[str, str]:
    return {
        "mac_id": "—", "device_id": "—", "device_name": "—", "mcu_id": "—",
        "firmware_id": "—", "boot_version": "—", "status": "—", "app_size": "—", "crc": "—",
    }


class UploadService:
    def __init__(self) -> None:
        self.adapter: WaveshareCANA | None = None
        self.port: str | None = None
        self.lock = threading.RLock()
        self.job_lock = threading.Lock()
        self.logs: deque[dict[str, str | int]] = deque(maxlen=1200)
        self.log_sequence = 0
        self.log_generation = 0
        self.status = {"connected": False, "port": None, "busy": False, "force_update": False, "phase": "Idle", "progress": 0, "message": "Disconnected"}
        self.controller = blank_controller()
        self.firmware: dict | None = None
        self.device_id: int | None = None

    def log(self, message: str, level: str = "info") -> None:
        self.log_sequence += 1
        self.logs.append({"id": self.log_sequence, "time": time.strftime("%H:%M:%S"), "message": message, "level": level})

    def connect(self, port: str, bitrate: int) -> None:
        with self.lock:
            self.disconnect()
            self.adapter = WaveshareCANA(port, bitrate)
            self.port = port
            self.status.update(connected=True, port=port, busy=False, force_update=False, phase="Ready", progress=0, message=f"Connected to {port}")
            self.log(f"Connected to Waveshare USB-CAN on {port} at {bitrate:,} bit/s", "success")

    def disconnect(self) -> None:
        with self.lock:
            if self.adapter:
                self.adapter.close()
            self.adapter = None
            self.port = None
            self.status.update(connected=False, port=None, busy=False, force_update=False, phase="Idle", progress=0, message="Disconnected")

    def _adapter(self) -> WaveshareCANA:
        if not self.adapter:
            raise RuntimeError("Connect the USB-CAN adapter first")
        return self.adapter

    @staticmethod
    def _frame(command: int, subcommand: int = 0, operation: int = 0, value: bytes = b"") -> bytes:
        """Build a frame for the bootloader's byte-3 operation/status layout."""
        return bytes([command, subcommand, 0, operation << CAN_OPERATION_SHIFT]) + value.ljust(4, b"\x00")[:4]

    @staticmethod
    def _pic_id_frame(subcommand: int) -> bytes:
        """Build a PIC-ID read request for the current bootloader framing."""
        return bytes([CMD_PIC_ID, subcommand, 0, CAN_READ << CAN_OPERATION_SHIFT, 0, 0, 0, 0])

    @staticmethod
    def _metadata_frame(chunk_number: int) -> bytes:
        """Build a metadata-chunk read request for the current bootloader framing."""
        return bytes([CMD_METADATA, chunk_number, 0, CAN_READ << CAN_OPERATION_SHIFT, 0, 0, 0, 0])

    @staticmethod
    def _status_frame() -> bytes:
        """Build a controller-mode read request for the current bootloader framing."""
        return bytes([CMD_STATUS, 0, 0, CAN_READ << CAN_OPERATION_SHIFT, 0, 0, 0, 0])

    @staticmethod
    def _app_crc_frame() -> bytes:
        """Build an application-CRC read request for the current bootloader framing."""
        return bytes([CMD_APP_CRC, 0, 0, CAN_READ << CAN_OPERATION_SHIFT, 0, 0, 0, 0])

    def _send(self, payload: bytes, description: str) -> None:
        self._adapter().send(BOOT_CAN_ID_HOST, payload)
        self.log(f"TX 0x{BOOT_CAN_ID_HOST:03X}  {payload.hex(' ').upper()}  · {description}")

    def _wait_for(self, matches: Callable[[bytes], bool], timeout: float) -> bytes:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            frame: CanFrame | None = self._adapter().receive(max(0.01, min(0.20, deadline - time.monotonic())))
            if frame is None:
                continue
            # Keep the activity log deliberately limited to bootloader traffic.
            if frame.can_id in (BOOT_CAN_ID_HOST, BOOT_CAN_ID_CLIENT):
                self.log(f"RX 0x{frame.can_id:03X}  {frame.data.hex(' ').upper()}")
            if frame.can_id == BOOT_CAN_ID_CLIENT and matches(frame.data):
                return frame.data
        raise TimeoutError("Timed out waiting for the controller response")

    @staticmethod
    def _reply(command: int, subcommand: int | None = None) -> Callable[[bytes], bool]:
        return lambda data: len(data) >= 4 and data[0] == command and data[2] == 0 and (subcommand is None or data[1] == subcommand)

    @staticmethod
    def _pic_id_reply(subcommand: int) -> Callable[[bytes], bool]:
        return lambda data: (
            len(data) >= 8
            and data[0] == CMD_PIC_ID
            and data[1] == subcommand
            and data[2] == 0
        )

    @staticmethod
    def _pic_id_success(reply: bytes, label: str) -> bytes:
        if ((reply[3] >> CAN_STATUS_SHIFT) & 0x03) != CAN_SUCCESS:
            raise RuntimeError(f"Controller rejected: {label}")
        return reply

    @staticmethod
    def _metadata_reply(chunk_number: int) -> Callable[[bytes], bool]:
        return lambda data: (
            len(data) >= 8
            and data[0] == CMD_METADATA
            and data[1] == chunk_number
            and data[2] == 0
        )

    @staticmethod
    def _metadata_success(reply: bytes, label: str) -> bytes:
        if ((reply[3] >> CAN_STATUS_SHIFT) & 0x03) != CAN_SUCCESS:
            raise RuntimeError(f"Controller rejected: {label}")
        return reply

    @staticmethod
    def _status_reply(data: bytes) -> bool:
        return len(data) >= 8 and data[0] == CMD_STATUS and data[2] == 0

    @staticmethod
    def _status_success(reply: bytes) -> bytes:
        if ((reply[3] >> CAN_STATUS_SHIFT) & 0x03) != CAN_SUCCESS:
            raise RuntimeError("Controller rejected: mode read")
        return reply

    def _read_controller_mode(self) -> str:
        response = self._status_success(
            self._request(self._status_frame(), "Read controller mode", self._status_reply)
        )
        return MODE_NAMES.get(response[1], f"Unknown (0x{response[1]:02X})")

    @staticmethod
    def _app_crc_reply(data: bytes) -> bool:
        return len(data) >= 8 and data[0] == CMD_APP_CRC and data[1] == 0 and data[2] == 0

    def _read_application_crc(self) -> str:
        response = self._request(
            self._app_crc_frame(),
            "Read application CRC",
            self._app_crc_reply,
            6.0,
        )
        if ((response[3] >> CAN_STATUS_SHIFT) & 0x03) != CAN_SUCCESS:
            return "Not available"
        return f"0x{int.from_bytes(response[4:8], 'big'):08X}"

    @staticmethod
    def _format_application_size(raw_size: bytes) -> str:
        if raw_size in (b"\x00\x00\x00\x00", b"\xff\xff\xff\xff", b"****"):
            return "Not available"
        if raw_size.isdigit():
            size = int(raw_size.decode("ascii"))
        else:
            size = int.from_bytes(raw_size, "big")
        return f"{size:,} bytes"

    @staticmethod
    def _format_boot_version(raw_version: bytes) -> str:
        version = raw_version.decode("ascii", errors="replace").rstrip("\x00")
        if len(version) == BOOT_VERSION_LENGTH and version.isascii() and version.isprintable():
            return f"{version[0]}.{version[1:3]}.{version[3:]}"
        return version or "Not available"

    def _read_metadata_bytes(self) -> bytes:
        metadata = bytearray()
        for chunk_number in range(1, METADATA_CHUNK_COUNT + 1):
            response = self._metadata_success(
                self._request(
                    self._metadata_frame(chunk_number),
                    f"Read metadata chunk {chunk_number}/{METADATA_CHUNK_COUNT}",
                    self._metadata_reply(chunk_number),
                ),
                f"metadata chunk {chunk_number}",
            )
            metadata.extend(response[4:8])
        return bytes(metadata[:METADATA_TRANSMITTED_LENGTH])

    def _read_metadata_info(self) -> tuple[str, str, str, str]:
        transmitted = self._read_metadata_bytes()
        mcu_id = transmitted[:MCU_ID_LENGTH].decode("ascii", errors="replace").rstrip("\x00")
        firmware_metadata = transmitted[MCU_ID_LENGTH:]
        firmware_id = firmware_metadata[:FIRMWARE_IDENTIFIER_LENGTH].decode("ascii", errors="replace").rstrip("\x00")
        app_size_start = FIRMWARE_IDENTIFIER_LENGTH
        app_size_end = app_size_start + APPLICATION_SIZE_LENGTH
        application_size = self._format_application_size(firmware_metadata[app_size_start:app_size_end])
        boot_version = self._format_boot_version(firmware_metadata[app_size_end:app_size_end + BOOT_VERSION_LENGTH])
        return mcu_id, firmware_id, application_size, boot_version

    def _read_mcu_id_and_firmware_id(self) -> None:
        self.status.update(phase="Reading MCU ID", message="Reading MCU ID and Firmware ID over CAN")
        metadata = self._read_metadata_bytes()
        self.controller["mcu_id"] = self._text_metadata_value(metadata[:MCU_ID_LENGTH]).rstrip("\x00")
        self.controller["firmware_id"] = self._text_metadata_value(
            metadata[MCU_ID_LENGTH:MCU_ID_LENGTH + FIRMWARE_IDENTIFIER_LENGTH]
        ).rstrip("\x00")
        self.status.update(phase="Ready", message="MCU ID and Firmware ID updated")
        self.log("MCU ID and Firmware ID read successfully", "success")

    @staticmethod
    def _text_metadata_value(value: bytes) -> str:
        return value.decode("ascii", errors="replace")

    @staticmethod
    def _build_mcu_id(fields: dict[str, object]) -> tuple[bytes, bytes, bytes]:
        values: dict[str, bytes] = {}
        for field, length in MCU_ID_FIELD_LENGTHS.items():
            value = fields.get(field)
            if not isinstance(value, str) or len(value) != length:
                raise RuntimeError(f"{field.replace('_', ' ').title()} must contain exactly {length} characters")
            try:
                encoded = value.encode("ascii")
            except UnicodeEncodeError as error:
                raise RuntimeError(f"{field.replace('_', ' ').title()} must use printable ASCII characters") from error
            if any(byte < 0x20 or byte > 0x7E for byte in encoded):
                raise RuntimeError(f"{field.replace('_', ' ').title()} must use printable ASCII characters")
            values[field] = encoded

        part_number = b"".join(values[field] for field in PART_NUMBER_FIELDS)
        model_number = b"".join(values[field] for field in MODEL_NUMBER_FIELDS)
        serial_number = b"".join(values[field] for field in SERIAL_NUMBER_FIELDS)
        mcu_id = part_number + model_number + serial_number
        if len(mcu_id) != MCU_ID_LENGTH:
            raise AssertionError("MCU ID field lengths do not total 34 bytes")
        return mcu_id, part_number, model_number

    def _write_mcu_id(self, mcu_id: bytes) -> None:
        for chunk_number in range(1, MCU_ID_WRITE_CHUNK_COUNT + 1):
            offset = (chunk_number - 1) * FRAME_PAYLOAD_SIZE
            response = self._success(
                self._request(
                    self._frame(CMD_METADATA, chunk_number, CAN_WRITE, mcu_id[offset:offset + FRAME_PAYLOAD_SIZE]),
                    f"Write MCU ID chunk {chunk_number}/{MCU_ID_WRITE_CHUNK_COUNT}",
                    self._reply(CMD_METADATA, chunk_number),
                ),
                f"MCU ID chunk {chunk_number} write",
            )
            response

    def _flash_mcu_id(self, mcu_id: bytes, part_number: bytes, model_number: bytes) -> None:
        self.status.update(phase="Reading metadata", message="Checking controller metadata before MCU ID update")
        metadata = self._read_metadata_bytes()
        stored_mcu_id = metadata[:MCU_ID_LENGTH]
        stored_firmware_id = metadata[MCU_ID_LENGTH:]
        stored_part_number = stored_firmware_id[:PART_NUMBER_LENGTH]
        stored_model_number = stored_firmware_id[PART_NUMBER_LENGTH:PART_NUMBER_LENGTH + MODEL_NUMBER_LENGTH]
        self.controller["mcu_id"] = self._text_metadata_value(stored_mcu_id).rstrip("\x00")
        self.controller["firmware_id"] = self._text_metadata_value(
            stored_firmware_id[:FIRMWARE_IDENTIFIER_LENGTH]
        )

        if stored_mcu_id != b"*" * MCU_ID_LENGTH:
            self.log("MCU ID update blocked: the controller already has an MCU ID", "warning")
            raise RuntimeError("MCU ID already exists on the controller; it was not changed")
        if stored_part_number != part_number or stored_model_number != model_number:
            self.log("MCU ID update blocked: entered Part/Model Number does not match controller firmware metadata", "warning")
            raise RuntimeError(
                "Part Number or Model Number does not match the controller firmware metadata "
                f"({self._text_metadata_value(stored_part_number)} / {self._text_metadata_value(stored_model_number)})"
            )

        self.status.update(phase="Flashing MCU ID", message="Writing validated MCU ID to controller")
        self._write_mcu_id(mcu_id)
        self.controller["mcu_id"] = self._text_metadata_value(mcu_id)
        self.status.update(phase="Complete", message="MCU ID updated successfully")
        self.log("MCU ID updated successfully", "success")

    def _request(self, payload: bytes, description: str, matches: Callable[[bytes], bool], timeout: float = 2.5) -> bytes:
        for attempt in range(1, MAX_REQUEST_ATTEMPTS + 1):
            self._send(payload, f"{description} · attempt {attempt}/{MAX_REQUEST_ATTEMPTS}")
            try:
                return self._wait_for(matches, timeout)
            except TimeoutError:
                if attempt == MAX_REQUEST_ATTEMPTS:
                    raise TimeoutError(f"No controller response after {MAX_REQUEST_ATTEMPTS} attempts: {description}")
                self.log(f"No response: {description}; retrying ({attempt}/{MAX_REQUEST_ATTEMPTS})", "warning")
        raise AssertionError("unreachable")

    @staticmethod
    def _success(reply: bytes, label: str) -> bytes:
        if ((reply[3] >> CAN_STATUS_SHIFT) & 0x03) != CAN_SUCCESS:
            raise RuntimeError(f"Controller rejected: {label}")
        return reply

    def _device_profile(self) -> dict:
        profile = DEVICE_UPLOAD_PROFILES.get(self.device_id)
        if profile is None:
            value = "unknown" if self.device_id is None else f"0x{self.device_id:08X}"
            raise RuntimeError(f"Unsupported controller device ID: {value}")
        return profile

    def _read_controller_info(self) -> None:
        self.status.update(phase="Reading controller information", message="Reading device data over CAN")
        values: list[int] = []
        for word in SUB_MAC_WORDS:
            response = self._pic_id_success(
                self._request(self._pic_id_frame(word), f"Read MAC ID word {word}", self._pic_id_reply(word)),
                f"MAC ID word {word}",
            )
            values.append(int.from_bytes(response[4:8], "big"))
        self.controller["mac_id"] = "-".join(f"{value:08X}" for value in values)

        response = self._pic_id_success(
            self._request(self._pic_id_frame(SUB_DEVICE_ID), "Read device ID", self._pic_id_reply(SUB_DEVICE_ID)),
            "device ID",
        )
        device_id = int.from_bytes(response[4:8], "big")
        self.device_id = device_id
        self.controller["device_id"] = f"0x{device_id:08X}"
        self.controller["device_name"] = DEVICE_NAMES.get(device_id, "Unknown PIC32 device")
        self.controller["status"] = self._read_controller_mode()
        self.controller["crc"] = self._read_application_crc()
        (
            self.controller["mcu_id"],
            self.controller["firmware_id"],
            self.controller["app_size"],
            self.controller["boot_version"],
        ) = self._read_metadata_info()
        self.status.update(phase="Ready", message="Controller information updated")
        self.log("Controller information read successfully", "success")

    def _boot_jump(self) -> None:
        response = self._success(self._request(self._frame(CMD_JUMP, SUB_BOOT_JUMP), "Jump to bootloader", self._reply(CMD_JUMP, SUB_BOOT_JUMP), 6.0), "bootloader jump")
        response  # Keeps the successful acknowledgement explicit for traceability.
        self.log("Controller is in bootloader mode", "success")
        time.sleep(0.25)

    def _probe_bootloader(self) -> bool:
        """Keep transmitting STAY_IN_BOOT while the controller is being reset.

        The bootloader services command 0x09 during its startup window and
        replies with 09 00 00 08 00 00 00 00 when it has remained active.
        """
        self.status.update(phase="Force update", message="Probing bootloader; reset the controller if needed")
        probe = self._frame(CMD_STAY_IN_BOOT)
        for attempt in range(1, FORCE_PROBE_ATTEMPTS + 1):
            self._adapter().send(BOOT_CAN_ID_HOST, probe)
            if attempt == 1 or attempt % 50 == 0:
                self.log(f"TX 0x{BOOT_CAN_ID_HOST:03X}  {probe.hex(' ').upper()}  · Force boot probe {attempt}/{FORCE_PROBE_ATTEMPTS}")

            deadline = time.monotonic() + 0.01
            while time.monotonic() < deadline:
                frame = self._adapter().receive(max(0.001, deadline - time.monotonic()))
                if frame is None:
                    break
                if frame.can_id in (BOOT_CAN_ID_HOST, BOOT_CAN_ID_CLIENT):
                    self.log(f"RX 0x{frame.can_id:03X}  {frame.data.hex(' ').upper()}")
                if frame.can_id == BOOT_CAN_ID_CLIENT and frame.data == EXPECTED_STAY_IN_BOOT_REPLY:
                    self.log("Bootloader detected and held in update mode", "success")
                    return True
            time.sleep(0.01)
        return False

    def _validate_size(self, size: int) -> None:
        response = self._success(self._request(self._frame(CMD_APP_SIZE, 0, CAN_COMPARE, size.to_bytes(4, "big")), "Validate firmware size", self._reply(CMD_APP_SIZE)), "firmware size")
        response

    def _erase(self) -> None:
        response = self._success(self._request(self._frame(CMD_APP_ERASE), "Erase application flash", self._reply(CMD_APP_ERASE), 20.0), "application erase")
        response

    def _send_firmware(self, image: bytes) -> None:
        profile = self._device_profile()
        self.log(f"{profile['family']} write profile: 1 KiB chunks, 256 four-byte CAN frames per chunk")
        chunks = (len(image) + CHUNK_SIZE - 1) // CHUNK_SIZE
        for number in range(chunks):
            chunk_index = (number % 255) + 1
            start = number * CHUNK_SIZE
            chunk = image[start:start + CHUNK_SIZE].ljust(CHUNK_SIZE, b"\xFF")
            for attempt in range(1, MAX_REQUEST_ATTEMPTS + 1):
                for offset in range(0, CHUNK_SIZE, FRAME_PAYLOAD_SIZE):
                    # Command, chunk number, reserved, write operation in byte 3,
                    # then four binary bytes.
                    # Keep the browser log compact: one entry represents these 256 CAN frames.
                    self._adapter().send(
                        BOOT_CAN_ID_HOST,
                        self._frame(CMD_APP_CHUNK, chunk_index, CAN_WRITE, chunk[offset:offset + FRAME_PAYLOAD_SIZE]),
                    )
                    time.sleep(0.001)
                self.log(
                    f"TX 0x{BOOT_CAN_ID_HOST:03X}  256 data frames · chunk {number + 1}/{chunks} "
                    f"({min(start + CHUNK_SIZE, len(image)):,}/{len(image):,} bytes) · attempt {attempt}/{MAX_REQUEST_ATTEMPTS}"
                )
                try:
                    response = self._success(self._wait_for(self._reply(CMD_APP_CHUNK, chunk_index), 7.0), f"chunk {number + 1}")
                    response
                    break
                except TimeoutError:
                    if attempt == MAX_REQUEST_ATTEMPTS:
                        raise TimeoutError(f"No acknowledgement for chunk {number + 1} after {MAX_REQUEST_ATTEMPTS} attempts")
                    self.log(f"No acknowledgement for chunk {number + 1}; retransmitting", "warning")
            self.status["progress"] = round((number + 1) * 100 / chunks)

    def _verify_crc(self, image: bytes) -> None:
        host_crc = zlib.crc32(image) & 0xFFFFFFFF
        response = self._success(
            self._request(self._app_crc_frame(), "Validate application CRC", self._app_crc_reply, 10.0),
            "application CRC",
        )
        device_crc = int.from_bytes(response[4:8], "big")
        self.controller["crc"] = f"0x{device_crc:08X}"
        if device_crc != host_crc:
            raise RuntimeError(f"CRC mismatch: file 0x{host_crc:08X}, controller 0x{device_crc:08X}")
        self.log(f"CRC verified: 0x{device_crc:08X}", "success")

    def _write_size(self, size: int) -> None:
        response = self._success(self._request(self._frame(CMD_APP_SIZE, 0, CAN_WRITE, size.to_bytes(4, "big")), "Write application size", self._reply(CMD_APP_SIZE)), "application size write")
        response
        self.controller["app_size"] = f"{size:,} bytes"

    def _app_jump(self) -> None:
        profile = self._device_profile()
        if profile["app_jump_ack"]:
            # PIC32AK confirms APP_JUMP before it enters the application.
            self._success(
                self._request(self._frame(CMD_JUMP, SUB_APP_JUMP), "Jump to application", self._reply(CMD_JUMP, SUB_APP_JUMP), 4.0),
                "application jump",
            )
            self.log("PIC32AK application-jump acknowledgement received", "success")
            return

        # PIC32MK enters the application before it can place a final ACK on CAN.
        self._send(self._frame(CMD_JUMP, SUB_APP_JUMP), "Jump to application")
        self.log("Application jump requested; controller restarts before a final CAN acknowledgement", "success")

    def _upload(self) -> None:
        if not self.firmware:
            raise RuntimeError("Select a .bin firmware file first")
        image = self.firmware["path"].read_bytes()
        if not image:
            raise RuntimeError("The selected firmware file is empty")
        self._read_controller_info()
        profile = self._device_profile()
        self.log(f"Detected {profile['name']}; using {profile['family']} firmware-write profile", "success")
        self.status.update(phase="Entering bootloader", message="Requesting bootloader mode")
        self._boot_jump()
        self.status.update(phase="Validating image size", message="Checking application partition")
        self._validate_size(len(image))
        self.status.update(phase="Erasing application", message="Erasing controller flash")
        self._erase()
        self.status.update(phase="Uploading firmware", message="Transferring application chunks", progress=0)
        self._send_firmware(image)
        self.status.update(phase="Validating CRC", message="Comparing firmware CRC")
        self._verify_crc(image)
        self.status.update(phase="Saving application size", message="Writing final image size")
        self._write_size(len(image))
        self.status.update(phase="Starting application", message="Jumping to updated application")
        self._app_jump()
        self.status.update(phase="Complete", progress=100, message="Firmware update completed successfully")
        self.log("Firmware update completed successfully", "success")

    def _force_upload(self) -> None:
        if not self.firmware:
            raise RuntimeError("Select a .bin firmware file first")
        if not self._probe_bootloader():
            raise RuntimeError("Bootloader probe failed. Reset or power-cycle the controller, then try Force update again.")
        self.log("Starting validated firmware update from forced bootloader mode", "success")
        self._upload()
        self.status.update(phase="Complete", message="Force update completed successfully")
        self.log("Force update completed successfully", "success")

    def _start_job(self, phase: str, task: Callable[[], None], force_update: bool = False) -> None:
        if not self.status["connected"]:
            raise RuntimeError("Connect the USB-CAN adapter first")
        if not self.job_lock.acquire(blocking=False):
            raise RuntimeError("Another controller operation is already running")
        self.status.update(busy=True, force_update=force_update, phase=phase, progress=0, message=phase)

        def worker() -> None:
            try:
                with self.lock:
                    task()
            except Exception as error:
                self.status.update(phase="Error", message=str(error))
                self.log(str(error), "error")
            finally:
                self.status["busy"] = False
                self.job_lock.release()

        threading.Thread(target=worker, daemon=True).start()

    def start_info_read(self) -> None:
        self._start_job("Reading controller information", self._read_controller_info)

    def start_update(self) -> None:
        self._start_job("Preparing firmware update", self._upload)

    def start_force_update(self) -> None:
        self._start_job("Preparing forced firmware update", self._force_upload, force_update=True)

    def start_mcu_id_flash(self, fields: dict[str, object]) -> None:
        mcu_id, part_number, model_number = self._build_mcu_id(fields)
        self._start_job("Preparing MCU ID update", lambda: self._flash_mcu_id(mcu_id, part_number, model_number))

    def start_mcu_id_read(self) -> None:
        self._start_job("Reading MCU ID", self._read_mcu_id_and_firmware_id)

    def clear_controller_info(self) -> None:
        if self.status["busy"]:
            raise RuntimeError("Wait for the active controller operation to finish")
        self.controller = blank_controller()
        self.device_id = None
        self.log("Controller information cleared")

    def clear_firmware(self) -> None:
        if self.status["busy"]:
            raise RuntimeError("Wait for the active controller operation to finish")

        firmware = self.firmware
        self.firmware = None
        if not firmware:
            return

        path = firmware["path"]
        try:
            path.resolve().relative_to(UPLOAD_DIR.resolve())
            path.unlink(missing_ok=True)
        except (OSError, ValueError) as error:
            self.log(f"Firmware selection cleared; local copy could not be removed: {error}", "warning")
        self.log(f"Firmware selection cleared: {firmware['name']}")

    def clear_logs(self) -> None:
        self.logs.clear()
        self.log_generation += 1


service = UploadService()
update_manager = UpdateManager(
    current_version=__version__,
    data_dir=user_data_dir(),
    is_busy=lambda: bool(service.status.get("busy")),
)


@app.context_processor
def inject_version():
    return {"app_version": __version__}


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/mcu-id")
def mcu_id_page():
    return render_template("mcu_id.html")


@app.get("/api/ports")
def ports():
    return jsonify([{"device": port.device, "description": port.description} for port in list_ports.comports()])


@app.post("/api/connect")
def connect():
    data = request.get_json(force=True)
    service.connect(str(data["port"]), int(data.get("bitrate", 500000)))
    return jsonify({"ok": True})


@app.post("/api/disconnect")
def disconnect():
    if service.status["busy"]:
        return jsonify({"error": "Wait for the active controller operation to finish"}), 409
    service.disconnect()
    return jsonify({"ok": True})


@app.post("/api/firmware")
def upload_file():
    file = request.files.get("firmware")
    if not file or not file.filename or not file.filename.lower().endswith(".bin"):
        return jsonify({"error": "Select a .bin firmware file"}), 400
    filename = secure_filename(file.filename)
    if not filename:
        return jsonify({"error": "Invalid firmware file name"}), 400
    path = UPLOAD_DIR / filename
    file.save(path)
    size = path.stat().st_size
    if not size:
        path.unlink(missing_ok=True)
        return jsonify({"error": "Firmware file is empty"}), 400
    content = path.read_bytes()
    service.firmware = {"name": filename, "path": path, "size": size, "crc": zlib.crc32(content) & 0xFFFFFFFF}
    service.log(f"Firmware loaded: {filename} ({size:,} bytes)", "success")
    return jsonify({"ok": True, "name": filename, "size": size, "crc": f"0x{service.firmware['crc']:08X}"})


@app.post("/api/firmware/clear")
def clear_firmware():
    service.clear_firmware()
    return jsonify({"ok": True})


@app.post("/api/controller/read")
def read_controller():
    service.start_info_read()
    return jsonify({"ok": True})


@app.post("/api/controller/clear")
def clear_controller_info():
    service.clear_controller_info()
    return jsonify({"ok": True})


@app.post("/api/update")
def update():
    service.start_update()
    return jsonify({"ok": True})


@app.post("/api/auth/verify")
def verify_protected_action_password():
    password = (request.get_json(silent=True) or {}).get("password", "")
    if not isinstance(password, str) or not hmac.compare_digest(password, PROTECTED_ACTION_PASSWORD):
        return jsonify({"error": "Incorrect password"}), 403
    return jsonify({"ok": True})


@app.post("/api/force-update")
def force_update():
    password = (request.get_json(silent=True) or {}).get("password", "")
    if not isinstance(password, str) or not hmac.compare_digest(password, PROTECTED_ACTION_PASSWORD):
        return jsonify({"error": "Incorrect password"}), 403
    service.start_force_update()
    return jsonify({"ok": True})


@app.post("/api/mcu-id")
def flash_mcu_id():
    service.start_mcu_id_flash(request.get_json(force=True))
    return jsonify({"ok": True})


@app.post("/api/mcu-id/read")
def read_mcu_id():
    service.start_mcu_id_read()
    return jsonify({"ok": True})


@app.get("/api/mcu-id/qr")
def mcu_id_qr():
    mcu_id = service.controller["mcu_id"]
    if len(mcu_id) != MCU_ID_LENGTH or mcu_id == "*" * MCU_ID_LENGTH:
        return jsonify({"error": "Read a valid MCU ID before creating its QR code"}), 404
    image = qrcode.make(mcu_id, border=2, box_size=6)
    output = BytesIO()
    image.save(output, format="PNG")
    return Response(output.getvalue(), mimetype="image/png", headers={"Cache-Control": "no-store"})


@app.post("/api/logs/clear")
def clear_logs():
    service.clear_logs()
    return jsonify({"ok": True})


@app.get("/api/logs/download")
def download_logs():
    content = "\n".join(
        f"{entry['time']} [{str(entry['level']).upper()}] {entry['message']}"
        for entry in service.logs
    )
    if content:
        content += "\n"
    return Response(
        content,
        mimetype="text/plain",
        headers={"Content-Disposition": "attachment; filename=bootloader-can-log.txt"},
    )


@app.get("/api/status")
def status():
    firmware = None if not service.firmware else {key: value for key, value in service.firmware.items() if key != "path"}
    try:
        after = max(0, int(request.args.get("after", "0")))
    except ValueError:
        after = 0
    logs = [entry for entry in service.logs if int(entry["id"]) > after]
    return jsonify({
        "status": service.status,
        "controller": service.controller,
        "firmware": firmware,
        "logs": logs,
        "log_generation": service.log_generation,
    })


LOCAL_HOSTNAMES = {"127.0.0.1", "localhost"}


@app.before_request
def guard_update_api():
    """Only this app's own pages may use the update API.

    Another website open in the user's browser could otherwise send requests to
    http://127.0.0.1:5000, and a rebinding attack could fake the Host header.
    """
    if not request.path.startswith("/api/update/"):
        return None
    if request.host.split(":")[0] not in LOCAL_HOSTNAMES:
        return jsonify({"error": "Forbidden"}), 403
    origin = request.headers.get("Origin")
    if origin and urlparse(origin).hostname not in LOCAL_HOSTNAMES:
        return jsonify({"error": "Forbidden"}), 403
    return None


@app.get("/api/update/state")
def update_state():
    return jsonify(update_manager.state())


@app.post("/api/update/check")
def update_check():
    return jsonify(update_manager.check(manual=True))


@app.post("/api/update/download")
def update_download():
    try:
        return jsonify(update_manager.start_download()), 202
    except UpdateError as error:
        return jsonify({"error": str(error)}), 409


@app.post("/api/update/install")
def update_install():
    try:
        return jsonify(update_manager.install())
    except UpdateBusy as error:
        return jsonify({"error": str(error)}), 409
    except UpdateError as error:
        return jsonify({"error": str(error)}), 400


@app.post("/api/update/settings")
def update_settings():
    payload = request.get_json(silent=True) or {}
    if not isinstance(payload.get("auto_check"), bool):
        return jsonify({"error": "auto_check must be true or false"}), 400
    update_manager.set_auto_check(payload["auto_check"])
    return jsonify(update_manager.state())


@app.errorhandler(Exception)
def handle_error(error):
    return jsonify({"error": str(error)}), 400


if __name__ == "__main__":
    app.run(host="127.0.0.1", port=5000, debug=False)
