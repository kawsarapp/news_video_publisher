; News Video Publisher - Native Windows 10/11 Inno Setup 6 Installer
; Builds NewsVideoPublisher-Setup-v<version>.exe with Desktop/Start Menu shortcuts,
; automatic user write permissions, Windows LongPaths (>260 chars), and clean Uninstaller.

#if FileExists("build_vars.iss")
  #include "build_vars.iss"
#endif

#ifndef MyAppVersion
  #define MyAppVersion "1.3.0"
#endif
#ifndef StageDir
  #define StageDir "..\..\build\win_stage"
#endif
#ifndef OutDir
  #define OutDir "..\..\dist"
#endif

#define MyAppName "News Video Publisher"
#define MyAppPublisher "News Video Publisher"
#define MyAppURL "https://github.com/kawsarapp/news_video_publisher"

[Setup]
AppId=NewsVideoPublisher.Windows.App
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/issues
AppUpdatesURL={#MyAppURL}/releases
; Install into C:\NewsVideoPublisher (NOT read-only Program Files) for smooth Python/Docker permissions
DefaultDirName={sd}\NewsVideoPublisher
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=admin
OutputDir={#OutDir}
OutputBaseFilename=NewsVideoPublisher-Setup-v{#MyAppVersion}
SetupIconFile=nvp_icon.ico
UninstallDisplayIcon={app}\installer\windows\nvp_icon.ico
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
CloseApplications=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a &Desktop shortcut (Start News Video Publisher)"; GroupDescription: "Additional shortcuts:"; Flags: checkedonce
Name: "autostart"; Description: "Start News Video Publisher &automatically in System Tray when Windows starts (24/7)"; GroupDescription: "Startup options:"; Flags: checkedonce

[Dirs]
Name: "{app}"; Permissions: users-modify
Name: "{app}\data"; Permissions: users-modify
Name: "{app}\data\inbox"; Permissions: users-modify
Name: "{app}\data\processing"; Permissions: users-modify
Name: "{app}\data\completed"; Permissions: users-modify
Name: "{app}\data\quarantine"; Permissions: users-modify
Name: "{app}\data\logs"; Permissions: users-modify
Name: "{app}\data\backups"; Permissions: users-modify
Name: "{app}\data\thumbnails"; Permissions: users-modify
Name: "{app}\data\fonts"; Permissions: users-modify
Name: "{app}\data\templates"; Permissions: users-modify
Name: "{app}\secrets"; Permissions: users-modify
Name: "{app}\secrets\accounts"; Permissions: users-modify

[Registry]
; Enable Windows LongPaths (>260 chars) so long Bangla filenames never fail
Root: HKLM; Subkey: "SYSTEM\CurrentControlSet\Control\FileSystem"; ValueType: dword; ValueName: "LongPathsEnabled"; ValueData: "1"

[Files]
Source: "{#StageDir}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{group}\Start News Video Publisher"; Filename: "{app}\2_Start_Publisher.bat"; WorkingDir: "{app}"; IconFilename: "{app}\installer\windows\nvp_icon.ico"
Name: "{group}\Start in System Tray (Hidden 24-7)"; Filename: "powershell.exe"; Parameters: "-NoProfile -WindowStyle Hidden -ExecutionPolicy Bypass -File ""{app}\scripts\windows_tray.ps1"""; WorkingDir: "{app}"; IconFilename: "{app}\installer\windows\nvp_icon.ico"
Name: "{group}\Stop News Video Publisher"; Filename: "{app}\3_Stop_Publisher.bat"; WorkingDir: "{app}"; IconFilename: "{app}\installer\windows\nvp_icon.ico"
Name: "{group}\Install or Repair Windows Tools"; Filename: "{app}\1_Install_Windows_Tools.bat"; WorkingDir: "{app}"; IconFilename: "{app}\installer\windows\nvp_icon.ico"
Name: "{group}\Uninstall {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\2_Start_Publisher.bat"; WorkingDir: "{app}"; IconFilename: "{app}\installer\windows\nvp_icon.ico"; Tasks: desktopicon

[Run]
Filename: "powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\scripts\windows_autostart.ps1"""; Flags: runhidden; Tasks: autostart
Filename: "{app}\1_Install_Windows_Tools.bat"; Description: "Install prerequisites (Python 3.12, FFmpeg, Docker) & setup environment"; Flags: postinstall shellexec skipifsilent
Filename: "{app}\2_Start_Publisher.bat"; Description: "Launch News Video Publisher Dashboard (http://127.0.0.1:8787)"; Flags: postinstall shellexec skipifsilent unchecked
