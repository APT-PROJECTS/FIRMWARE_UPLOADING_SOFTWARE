# PyInstaller spec. Build with:  pyinstaller --noconfirm firmware_uploader.spec
# Windows: one-folder build (faster start-up and fewer antivirus false positives
# than one-file). The Inno Setup script packages the resulting folder.
import sys

APP_NAME = "FirmwareUploader"
is_windows = sys.platform == "win32"

a = Analysis(
    ["desktop.py"],
    pathex=["."],
    datas=[("templates", "templates"), ("static", "static")],
    hiddenimports=["serial.tools.list_ports"],
    excludes=["tkinter", "unittest", "pydoc"],
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name=APP_NAME,
    console=not is_windows,          # no console window on Windows
    icon="processor.ico" if is_windows else None,
    upx=False,                       # UPX packing raises antivirus false positives
)
coll = COLLECT(exe, a.binaries, a.datas, name=APP_NAME, upx=False)
