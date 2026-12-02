"""Desktop entry point: runs the Flask app locally inside a native window.

    python desktop.py              # normal desktop window
    python desktop.py --no-window  # server only (development / smoke tests)
"""
from __future__ import annotations

import argparse
import os
import socket
import sys
import threading
from typing import Optional

from werkzeug.serving import BaseWSGIServer, make_server

from paths import user_data_dir
from version import __version__

HOST = "127.0.0.1"
# The browser engine keys localStorage (theme, MCU ID configuration) by origin,
# including the port, so the port must stay the same between launches.
PREFERRED_PORT = 5000
# Held for the lifetime of the process so a second copy cannot start and fight
# the first one for the COM port.
INSTANCE_LOCK_PORT = 47653
WINDOW_TITLE = "AproposDrive Firmware Uploader"
WINDOWS_MUTEX_NAME = "AproposDriveFirmwareUploaderMutex"  # also used by the installer


def acquire_instance_lock() -> Optional[socket.socket]:
    """Return a held lock, or None if another instance is already running."""
    lock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        lock.bind((HOST, INSTANCE_LOCK_PORT))
    except OSError:
        lock.close()
        return None
    return lock


def create_windows_mutex():
    """Named mutex so the installer can detect (and close) a running copy.

    Returns the handle; the mutex exists only while the handle is open.
    """
    if sys.platform != "win32":
        return None
    import ctypes

    kernel32 = ctypes.windll.kernel32
    kernel32.CreateMutexW.restype = ctypes.c_void_p
    return kernel32.CreateMutexW(None, False, WINDOWS_MUTEX_NAME)


def close_windows_mutex(handle) -> None:
    if sys.platform == "win32" and handle:
        import ctypes

        ctypes.windll.kernel32.CloseHandle(ctypes.c_void_p(handle))


def start_server(flask_app) -> BaseWSGIServer:
    """Bind the preferred port, falling back to any free port if it is taken."""
    try:
        server = make_server(HOST, PREFERRED_PORT, flask_app, threaded=True)
    except (OSError, SystemExit):
        # werkzeug calls sys.exit(1) itself when the port is already in use.
        server = make_server(HOST, 0, flask_app, threaded=True)
    threading.Thread(target=server.serve_forever, name="flask-server", daemon=True).start()
    return server


def show_message(title: str, message: str) -> None:
    if sys.platform == "win32":
        import ctypes

        ctypes.windll.user32.MessageBoxW(None, message, title, 0x40)
    else:
        print(f"{title}: {message}", file=sys.stderr)


def run_window(url: str, service) -> None:
    import webview

    # Needed for the CAN log download button.
    webview.settings["ALLOW_DOWNLOADS"] = True

    window = webview.create_window(
        WINDOW_TITLE, url, width=1280, height=860, min_size=(960, 640)
    )

    def on_closing():
        # Closing mid-transfer can leave a controller with a partial image.
        if service.status.get("busy"):
            return window.create_confirmation_dialog(
                "Operation in progress",
                "A controller operation is still running. Closing now may leave the "
                "controller with an incomplete firmware image.\n\nClose anyway?",
            )
        return True

    window.events.closing += on_closing
    webview.start(private_mode=False, storage_path=str(user_data_dir() / "webview"))


def main() -> int:
    parser = argparse.ArgumentParser(description=WINDOW_TITLE)
    parser.add_argument("--no-window", action="store_true", help="serve only; do not open a window")
    args = parser.parse_args()

    lock = acquire_instance_lock()
    if lock is None:
        show_message(WINDOW_TITLE, "The firmware uploader is already running.")
        return 1
    mutex = create_windows_mutex()

    from app import app as flask_app, service, update_manager  # imported late so the lock is taken first

    def release_guards() -> None:
        """Let the installer see that no copy is running."""
        close_windows_mutex(mutex)
        lock.close()

    def exit_for_update() -> None:
        try:
            service.disconnect()
        finally:
            os._exit(0)

    update_manager.set_hooks(release=release_guards, exit_app=exit_for_update)
    update_manager.start_background_checks()

    server = start_server(flask_app)
    url = f"http://{HOST}:{server.server_port}/"
    print(f"{WINDOW_TITLE} v{__version__} serving on {url}", flush=True)

    try:
        if args.no_window:
            threading.Event().wait()  # until Ctrl+C
        else:
            run_window(url, service)
    except KeyboardInterrupt:
        pass
    finally:
        try:
            service.disconnect()
        except Exception:
            pass
        server.shutdown()
        lock.close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
