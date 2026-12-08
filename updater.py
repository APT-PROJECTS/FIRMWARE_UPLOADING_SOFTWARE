"""Check for, download and install application updates.

The update source is a static ``latest.json`` manifest plus installer files,
for example in S3 behind CloudFront. Manifest format::

    {
      "version": "1.2.0",
      "released": "2026-12-02",
      "notes": "What changed",
      "mandatory": false,
      "platforms": {
        "windows-x64": {"url": "FirmwareUploader-Setup-1.2.0.exe",
                         "sha256": "<64 hex characters>", "size": 31457280}
      }
    }

Rules enforced here: HTTPS only (plain HTTP just for localhost testing), the
installer must come from the same host as the manifest, the file name is
restricted, and the SHA-256 and size must match before anything is run.
Network problems never raise to the caller; an offline machine just stays quiet.
"""
from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable, Optional
from urllib.parse import urljoin, urlparse

# Set to the CloudFront address of latest.json once the S3 bucket exists.
# While empty (and no environment override) update checking is switched off.
DEFAULT_MANIFEST_URL = "https://d2m2okviksvkdu.cloudfront.net/latest.json"
MANIFEST_URL_ENV = "FIRMWARE_UPDATE_MANIFEST_URL"

CHECK_TIMEOUT_S = 3
DOWNLOAD_TIMEOUT_S = 20
MAX_MANIFEST_BYTES = 1_000_000
MAX_INSTALLER_BYTES = 500 * 1024 * 1024
MAX_NOTES_CHARS = 2000
CHECK_INTERVAL_S = 6 * 60 * 60

INSTALLER_NAME_RE = re.compile(r"^FirmwareUploader-Setup-([0-9][0-9A-Za-z.\-]*)\.exe$")
SHA256_RE = re.compile(r"^[0-9a-fA-F]{64}$")
LOCAL_HOSTS = {"127.0.0.1", "localhost", "::1"}
USER_AGENT = "AproposDriveFirmwareUploader-Updater"


class UpdateError(Exception):
    """A problem the user should be told about."""


class UpdateBusy(UpdateError):
    """A controller operation is running, so installing now is unsafe."""


def parse_version(text) -> Optional[tuple]:
    """'1.01.01' -> (1, 1, 1). Trailing zeros are ignored so 1.2 == 1.2.0."""
    if not isinstance(text, str):
        return None
    match = re.fullmatch(r"v?(\d+(?:\.\d+)*)", text.strip())
    if not match:
        return None
    parts = [int(p) for p in match.group(1).split(".")]
    while len(parts) > 1 and parts[-1] == 0:
        parts.pop()
    return tuple(parts)


def is_newer(candidate: str, current: str) -> bool:
    new, old = parse_version(candidate), parse_version(current)
    return new is not None and old is not None and new > old


def current_platform_key() -> Optional[str]:
    machine = platform.machine().lower()
    if sys.platform == "win32" and machine in ("amd64", "x86_64"):
        return "windows-x64"
    return None  # macOS and Linux are not supported yet


def validate_url(url: str, manifest_url: str) -> str:
    parsed, base = urlparse(url), urlparse(manifest_url)
    host = parsed.hostname or ""
    if parsed.scheme == "https":
        pass
    elif parsed.scheme == "http" and host in LOCAL_HOSTS:
        pass  # local testing only
    else:
        raise UpdateError("Update downloads must use HTTPS")
    if (host, parsed.port) != (base.hostname, base.port):
        raise UpdateError("Installer must be hosted next to the update manifest")
    if not INSTALLER_NAME_RE.match(Path(parsed.path).name):
        raise UpdateError("Unexpected installer file name")
    return url


def sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def launch_installer(path: Path) -> None:
    """Start the Inno Setup installer detached so it outlives this process."""
    if sys.platform != "win32":
        raise UpdateError("Automatic installation is only supported on Windows")
    flags = subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP
    subprocess.Popen(
        [str(path), "/SILENT", "/NORESTART", "/CLOSEAPPLICATIONS"],
        creationflags=flags,
        close_fds=True,
    )


class UpdateManager:
    def __init__(
        self,
        current_version: str,
        data_dir: Path,
        is_busy: Callable[[], bool] = lambda: False,
        manifest_url: Optional[str] = None,
        platform_key: Optional[str] = None,
        launcher: Callable[[Path], None] = launch_installer,
    ) -> None:
        self.current_version = current_version
        self.manifest_url = (
            manifest_url
            if manifest_url is not None
            else (os.environ.get(MANIFEST_URL_ENV) or DEFAULT_MANIFEST_URL)
        ).strip()
        self.platform_key = platform_key if platform_key is not None else current_platform_key()
        self._is_busy = is_busy
        self._launcher = launcher
        self._release_hook: Callable[[], None] = lambda: None
        self._exit_hook: Callable[[], None] = lambda: os._exit(0)
        self._settings_path = Path(data_dir) / "settings.json"
        self._updates_dir = Path(data_dir) / "updates"
        self._lock = threading.RLock()
        self._pending: Optional[dict] = None
        self._state = {
            "state": "idle",
            "latest": None,
            "progress": 0,
            "message": None,
            "check_error": None,
            "last_checked": None,
        }
        self._cleanup_old_installers()

    # ---- configuration -------------------------------------------------
    @property
    def configured(self) -> bool:
        return bool(self.manifest_url)

    @property
    def supported(self) -> bool:
        return self.platform_key is not None

    def set_hooks(self, release=None, exit_app=None) -> None:
        """release: free the single-instance guards; exit_app: end the process."""
        if release:
            self._release_hook = release
        if exit_app:
            self._exit_hook = exit_app

    def _read_settings(self) -> dict:
        try:
            data = json.loads(self._settings_path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    @property
    def auto_check_enabled(self) -> bool:
        return bool(self._read_settings().get("update_check_enabled", True))

    def set_auto_check(self, enabled: bool) -> None:
        settings = self._read_settings()
        settings["update_check_enabled"] = bool(enabled)
        self._settings_path.parent.mkdir(parents=True, exist_ok=True)
        temp = self._settings_path.with_suffix(".tmp")
        temp.write_text(json.dumps(settings, indent=2), encoding="utf-8")
        os.replace(temp, self._settings_path)

    # ---- state ---------------------------------------------------------
    def state(self) -> dict:
        with self._lock:
            snapshot = dict(self._state)
        snapshot.update(
            current_version=self.current_version,
            configured=self.configured,
            supported=self.supported,
            auto_check=self.auto_check_enabled,
        )
        return snapshot

    def _set(self, **changes) -> None:
        with self._lock:
            self._state.update(changes)

    # ---- checking ------------------------------------------------------
    def check(self, manual: bool = False) -> dict:
        """Look for a newer version. Never raises; failures only change state."""
        if not self.configured or not self.supported:
            return self.state()
        if not manual and not self.auto_check_enabled:
            return self.state()
        with self._lock:
            if self._state["state"] in ("downloading", "ready", "installing"):
                return self.state()
        try:
            info = self._parse_manifest(self._fetch_manifest())
        except urllib.error.HTTPError as error:
            self._check_failed(f"The update server returned an error ({error.code}).")
        except (urllib.error.URLError, OSError, TimeoutError):
            self._check_failed("Could not reach the update server.")
        except (UpdateError, ValueError) as error:
            self._check_failed(f"Update information is invalid: {error}")
        else:
            self._set(check_error=None)
            self._apply_manifest(info)
        return self.state()

    def _check_failed(self, message: str) -> None:
        """Remember why the check failed without discarding an update found earlier."""
        with self._lock:
            self._state["check_error"] = message
            if self._pending is None:
                self._state.update(state="check_failed", message=None)

    def _fetch_manifest(self) -> dict:
        parsed = urlparse(self.manifest_url)
        if parsed.scheme != "https" and not (parsed.scheme == "http" and parsed.hostname in LOCAL_HOSTS):
            raise UpdateError("Manifest URL must use HTTPS")
        request = urllib.request.Request(self.manifest_url, headers={"User-Agent": USER_AGENT})
        with urllib.request.urlopen(request, timeout=CHECK_TIMEOUT_S) as response:
            body = response.read(MAX_MANIFEST_BYTES + 1)
        if len(body) > MAX_MANIFEST_BYTES:
            raise UpdateError("manifest is too large")
        data = json.loads(body.decode("utf-8"))
        if not isinstance(data, dict):
            raise UpdateError("manifest is not an object")
        return data

    def _parse_manifest(self, data: dict) -> dict:
        version = data.get("version")
        if parse_version(version) is None:
            raise UpdateError("bad version")
        entry = (data.get("platforms") or {}).get(self.platform_key)
        if entry is None:
            # Not an error: this release simply has no build for this platform.
            return {"version": version, "entry": None}
        sha, size = entry.get("sha256"), entry.get("size")
        if not isinstance(sha, str) or not SHA256_RE.match(sha):
            raise UpdateError("bad checksum")
        if not isinstance(size, int) or isinstance(size, bool) or not 0 < size <= MAX_INSTALLER_BYTES:
            raise UpdateError("bad size")
        url = validate_url(urljoin(self.manifest_url, str(entry.get("url", ""))), self.manifest_url)
        notes = data.get("notes")
        return {
            "version": version,
            "entry": {"url": url, "sha256": sha.lower(), "size": size},
            "notes": notes[:MAX_NOTES_CHARS] if isinstance(notes, str) else "",
            "mandatory": data.get("mandatory") is True,
            "released": data.get("released") if isinstance(data.get("released"), str) else None,
        }

    def _apply_manifest(self, info: dict) -> None:
        checked = datetime.now(timezone.utc).isoformat(timespec="seconds")
        if info["entry"] is None or not is_newer(info["version"], self.current_version):
            changes = dict(state="up_to_date", latest=None, progress=0, message=None, last_checked=checked)
            pending, latest = None, None
        else:
            entry = info["entry"]
            path = self._updates_dir / Path(urlparse(entry["url"]).path).name
            pending = {**entry, "path": path}
            latest = {
                "version": info["version"],
                "notes": info["notes"],
                "mandatory": info["mandatory"],
                "released": info["released"],
                "size": entry["size"],
            }
            try:  # hash outside the lock: it can take a moment on a large file
                have_file = path.is_file() and path.stat().st_size == entry["size"] and sha256_file(path) == entry["sha256"]
            except OSError:
                have_file = False
            changes = dict(
                state="ready" if have_file else "available",
                latest=latest,
                progress=100 if have_file else 0,
                message=None,
                last_checked=checked,
            )
        with self._lock:
            # A check that was waiting on the network may finish after a download or
            # install has begun; it must not reset that work back to "available".
            if self._state["state"] in ("downloading", "ready", "installing"):
                return
            self._pending = pending
            self._state.update(changes)

    # ---- downloading ---------------------------------------------------
    def start_download(self) -> dict:
        with self._lock:
            if self._pending is None or self._state["state"] not in ("available", "error"):
                raise UpdateError("There is no update to download")
            self._state.update(state="downloading", progress=0, message=None)
        threading.Thread(target=self._download, name="update-download", daemon=True).start()
        return self.state()

    def _download(self) -> None:
        pending = self._pending
        dest: Path = pending["path"]
        part = dest.with_name(dest.name + ".part")
        try:
            self._updates_dir.mkdir(parents=True, exist_ok=True)
            digest, received, size = hashlib.sha256(), 0, pending["size"]
            request = urllib.request.Request(pending["url"], headers={"User-Agent": USER_AGENT})
            with urllib.request.urlopen(request, timeout=DOWNLOAD_TIMEOUT_S) as response, open(part, "wb") as out:
                while True:
                    chunk = response.read(64 * 1024)
                    if not chunk:
                        break
                    received += len(chunk)
                    if received > size:
                        raise UpdateError("Download is larger than expected")
                    digest.update(chunk)
                    out.write(chunk)
                    self._set(progress=int(received * 100 / size))
            if received != size:
                raise UpdateError("Download was incomplete")
            if digest.hexdigest() != pending["sha256"]:
                raise UpdateError("Downloaded file failed its integrity check")
            os.replace(part, dest)
            self._set(state="ready", progress=100, message=None)
        except UpdateError as error:
            self._fail_download(part, str(error))
        except (urllib.error.URLError, OSError, TimeoutError):
            self._fail_download(part, "Download failed. Check your internet connection and try again.")
        except Exception as error:  # e.g. a connection cut mid-transfer; never leave the UI stuck on "Downloading"
            self._fail_download(part, f"Download failed unexpectedly ({type(error).__name__}). Try again.")

    def _fail_download(self, part: Path, message: str) -> None:
        part.unlink(missing_ok=True)
        self._set(state="error", progress=0, message=message)

    # ---- installing ----------------------------------------------------
    def install(self) -> dict:
        with self._lock:
            if self._pending is None or self._state["state"] != "ready":
                raise UpdateError("No downloaded update is ready to install")
            pending = dict(self._pending)
        if self._is_busy():
            raise UpdateBusy("Finish the active controller operation before installing the update")
        path: Path = pending["path"]
        # Re-check the file right before running it; it sat on disk since download.
        try:
            intact = path.is_file() and sha256_file(path) == pending["sha256"]
        except OSError:
            intact = False
        if not intact:
            self._discard(path)
            message = "The downloaded update is missing or damaged. Antivirus software may have removed it. Download it again."
            self._set(state="error", progress=0, message=message)
            raise UpdateError(message)
        try:
            self._launcher(path)
        except OSError as error:
            # Keep the verified file so the user can retry, or run it by hand.
            code = getattr(error, "winerror", None) or error.errno
            message = (
                f"Windows could not start the installer (error {code}). Security software may have "
                f"blocked it. You can retry, or run this file yourself: {path}"
            )
            self._set(state="ready", message=message)
            raise UpdateError(message)
        self._set(state="installing", message="Installing update. The app will restart.")
        try:
            self._release_hook()
        finally:
            threading.Timer(1.0, self._exit_hook).start()
        return self.state()

    @staticmethod
    def _discard(path: Path) -> None:
        try:
            path.unlink(missing_ok=True)
        except OSError:
            pass

    # ---- housekeeping --------------------------------------------------
    def _cleanup_old_installers(self) -> None:
        """Delete leftovers: partial downloads and installers already applied."""
        try:
            files = list(self._updates_dir.iterdir())
        except OSError:
            return
        for item in files:
            try:
                match = INSTALLER_NAME_RE.match(item.name)
                if item.name.endswith(".part") or (match and not is_newer(match.group(1), self.current_version)):
                    item.unlink()
            except OSError:
                pass

    def start_background_checks(self, initial_delay: float = 10.0, interval: float = CHECK_INTERVAL_S) -> None:
        if not (self.configured and self.supported):
            return

        def loop() -> None:
            time.sleep(initial_delay)
            while True:
                try:
                    self.check(manual=False)
                except Exception:
                    pass
                time.sleep(interval)

        threading.Thread(target=loop, name="update-check", daemon=True).start()
