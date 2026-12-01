# Local Windows build. Usage:  .\scripts\build_windows.ps1 -Version 1.2.0
# Requires Python 3.12 and Inno Setup 6 (iscc.exe on PATH).
param([string]$Version = "")

$ErrorActionPreference = "Stop"
Set-Location (Split-Path $PSScriptRoot -Parent)

if ($Version) {
    Set-Content -Path version.py -Value "__version__ = `"$Version`"" -Encoding utf8
} else {
    $Version = (python -c "from version import __version__; print(__version__)")
}

python -m pip install -r requirements-build.txt
pyinstaller --noconfirm firmware_uploader.spec
iscc "/DAppVersion=$Version" installer\firmware_uploader.iss
Write-Host "Installer: installer\Output\FirmwareUploader-Setup-$Version.exe"
