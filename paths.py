"""Filesystem locations that work both from source and from a PyInstaller build."""
from __future__ import annotations

import os
import sys
from pathlib import Path

APP_DIR_NAME = "AproposDriveFirmwareUploader"


def is_frozen() -> bool:
    return bool(getattr(sys, "frozen", False))


def resource_dir() -> Path:
    """Read-only folder that holds templates/ and static/."""
    if is_frozen():
        return Path(getattr(sys, "_MEIPASS", Path(sys.executable).parent))
    return Path(__file__).resolve().parent


def user_data_dir() -> Path:
    """Per-user writable folder for uploads, logs and browser storage.

    The installed program folder is not writable for normal users, so nothing
    may be written next to the executable.
    """
    override = os.environ.get("FIRMWARE_UPLOADER_DATA_DIR")
    if override:
        base = Path(override)
    elif sys.platform == "win32":
        base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / "AppData" / "Local") / APP_DIR_NAME
    elif sys.platform == "darwin":
        base = Path.home() / "Library" / "Application Support" / APP_DIR_NAME
    else:
        base = Path(os.environ.get("XDG_DATA_HOME") or Path.home() / ".local" / "share") / APP_DIR_NAME
    base.mkdir(parents=True, exist_ok=True)
    return base
