; Inno Setup script. Build with:
;   iscc /DAppVersion=1.2.0 installer\firmware_uploader.iss
; Expects the PyInstaller output in dist\FirmwareUploader\.

#ifndef AppVersion
  #define AppVersion "0.0.0"
#endif

#define AppName "AproposDrive Firmware Uploader"
#define AppExe "FirmwareUploader.exe"

[Setup]
; Never change AppId: it is how Windows (and later updates) recognise the installed app.
AppId={{EE50910D-4E42-4EDC-9110-A61FA51380A5}
AppName={#AppName}
AppVersion={#AppVersion}
AppPublisher=APT Projects
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
; Per-user install: no admin prompt, so in-app updates can run silently.
PrivilegesRequired=lowest
OutputDir=Output
OutputBaseFilename=FirmwareUploader-Setup-{#AppVersion}
SetupIconFile=..\processor.ico
UninstallDisplayIcon={app}\{#AppExe}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesInstallIn64BitMode=x64compatible
; Matches the named mutex created by desktop.py; the installer closes a running copy.
AppMutex=AproposDriveFirmwareUploaderMutex
CloseApplications=yes
RestartApplications=no

[Files]
Source: "..\dist\FirmwareUploader\*"; DestDir: "{app}"; Flags: recursesubdirs ignoreversion

[Icons]
Name: "{group}\{#AppName}"; Filename: "{app}\{#AppExe}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\{#AppExe}"; Tasks: desktopicon

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; Flags: unchecked

[Run]
Filename: "{app}\{#AppExe}"; Description: "Launch {#AppName}"; Flags: nowait postinstall skipifsilent
; In-app updates run the installer silently: reopen the app when it finishes.
Filename: "{app}\{#AppExe}"; Flags: nowait; Check: WizardSilent
