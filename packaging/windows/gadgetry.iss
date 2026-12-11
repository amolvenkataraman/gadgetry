; Inno Setup script for Gadgetry (optional; wraps the PyInstaller onedir build in a setup.exe).
; UNSIGNED and UNTESTED. Inno Setup is free (https://jrsoftware.org/isinfo.php).
;
; Build, after `pyinstaller packaging/pyinstaller/gadgetry.spec` produced dist\gadgetry\ :
;   "C:\Program Files (x86)\Inno Setup 6\ISCC.exe" /DAppVersion=0.1.0 packaging\windows\gadgetry.iss
; Output: packaging\windows\Output\gadgetry-<version>-setup.exe
;
; Installs per user by default (no admin prompt); the user can pick "all users" in the wizard.
; adb is NOT included: Google's platform-tools zip is under the Android SDK licence, which does not allow
; redistribution. Users put adb.exe (+ AdbWinApi.dll, AdbWinUsbApi.dll) next to gadgetry.exe or on PATH,
; or set GADGETRY_ADB. See packaging/BUILDING.md.
; What is written to work on Windows (untested): phones (adb) and GoPros (Open GoPro over HTTP), and importing from
; any folder or a card reader's drive letter. Cameras (WPD) and SD card management depend on the camera_win and
; storage_win backends; until they exist the app says why on a plain status page. See README.md, "Platforms".

#ifndef AppVersion
  #define AppVersion "0.1.0"
#endif
#define AppName "Gadgetry"
#define AppId "com.amolven.gadgetry"
#define SrcDir "..\..\dist\gadgetry"

[Setup]
; AppId must never change between versions (it identifies the installation for upgrades/uninstall).
AppId={{B4EEC2F1-1420-40CE-A84B-F70336D3A8C3}
AppName={#AppName}
AppVersion={#AppVersion}
AppVerName={#AppName} {#AppVersion}
AppPublisher=Amol Venkataraman
AppPublisherURL=https://github.com/amolvenkataraman/gadgetry
AppSupportURL=https://github.com/amolvenkataraman/gadgetry/issues
DefaultDirName={autopf}\{#AppName}
DefaultGroupName={#AppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=dialog
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
OutputDir=Output
OutputBaseFilename=gadgetry-{#AppVersion}-setup
SetupIconFile=..\icons\com.amolven.gadgetry.ico
UninstallDisplayIcon={app}\gadgetry.exe
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
LicenseFile=..\..\LICENSE

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "{cm:CreateDesktopIcon}"; GroupDescription: "{cm:AdditionalIcons}"; Flags: unchecked

[Files]
Source: "{#SrcDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#AppName}"; Filename: "{app}\gadgetry.exe"; AppUserModelID: "{#AppId}"
Name: "{autodesktop}\{#AppName}"; Filename: "{app}\gadgetry.exe"; Tasks: desktopicon; AppUserModelID: "{#AppId}"

[Run]
Filename: "{app}\gadgetry.exe"; Description: "{cm:LaunchProgram,{#AppName}}"; Flags: nowait postinstall skipifsilent
