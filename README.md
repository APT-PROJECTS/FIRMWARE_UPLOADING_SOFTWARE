# PIC32MK / PIC32AK CAN Firmware Uploader

Offline Flask service tool for programming supported PIC32MK and PIC32AK applications through a Waveshare USB-CAN-A adapter. It uses only local serial/CAN communication; it does not download firmware or send reports. The only network access is the optional software-update check described below, which sends no data about your controllers.

## Run

Desktop window (same as the installed app):

```powershell
python -m pip install -r requirements.txt
python desktop.py
```

Browser only (development): `python app.py`, then open `http://127.0.0.1:5000`.
`python desktop.py --no-window` serves without opening a window.

Choose the Waveshare COM port and CAN bitrate, then connect. Only one copy of the app can run at a time.

## Build the Windows installer

Requires Python 3.12 and [Inno Setup 6](https://jrsoftware.org/isinfo.php) (`iscc` on PATH):

```powershell
.\scripts\build_windows.ps1 -Version 1.2.0
```

This runs PyInstaller (`firmware_uploader.spec`) and then Inno Setup, producing `installer\Output\FirmwareUploader-Setup-<version>.exe`. The app version lives in `version.py`. The installer is per-user (no administrator rights needed). The app needs the Microsoft Edge WebView2 runtime, which is included with Windows 11 and current Windows 10.

## Update sequence

`Read controller data → jump to bootloader → validate image size → erase → transfer 1 KiB chunks → CRC validation → write image size → jump to application`

Use **Force update** when the normal application cannot accept the bootloader-jump request. It sends `STAY_IN_BOOT` (`0x09`) repeatedly for about 20 seconds; reset or power-cycle the controller during that period. Once the bootloader replies, the tool performs the same validated update sequence.

Each request that expects an acknowledgement retries up to five times. The CAN log filters to bootloader IDs `0x0B0` (host) and `0x0B1` (controller), retaining the most recent 1,200 entries. The final application jump intentionally has no retry because the controller resets before it can acknowledge that frame.

The uploader follows the CAN protocol in this repository's `src/middleware/boot_handler.[ch]`. Firmware files are stored temporarily in the per-user data folder (`%LOCALAPPDATA%\AproposDriveFirmwareUploader\uploads` on Windows) and are deleted when cleared or on the next start.

## Software updates

Installed copies can check a `latest.json` file for a newer version, download the installer, verify its SHA-256 and size, and install it after the user clicks **Install and restart**. Installing is refused while a controller operation is running. If the update server cannot be reached (for example, no internet), nothing is shown.

- Checking is off until an update address is configured: set `DEFAULT_MANIFEST_URL` in `updater.py` (or the `FIRMWARE_UPDATE_MANIFEST_URL` environment variable for testing).
- Users can turn automatic checks off in the sidebar (**Software updates**). The setting is stored in `%LOCALAPPDATA%\AproposDriveFirmwareUploader\settings.json`.
- Only `https://` addresses are accepted (plain `http://` only for `127.0.0.1`/`localhost` testing), and the installer must be served from the same host as `latest.json`.
- Windows only for now.

Create `latest.json` for a built installer (the two files go in the same folder):

```powershell
python scripts\make_manifest.py installer\Output\FirmwareUploader-Setup-1.2.0.exe --version 1.2.0 --notes "What changed"
```

Run the tests with `python -m unittest discover -s tests -t .`.
