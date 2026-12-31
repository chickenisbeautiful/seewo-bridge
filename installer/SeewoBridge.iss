; Inno Setup script for the foolproof Windows installer of seewo-bridge.
; Build with installer\build-installer.ps1 (it prepares payload\ and calls ISCC).
; Per-user install: no administrator rights, no firewall prompt, loopback only.

#define MyAppName "希沃亲情留言桥接"
#define MyAppVersion "1.0.0"
#define MyAppPublisher "seewo-bridge"
#define MyAppURL "https://github.com/chickenisbeautiful/seewo-bridge"
#define MyAppExeName "Open-Panel.ps1"

[Setup]
AppId={{8F4B7B6E-2C1A-4E77-9B8E-5D1C2A9F7B31}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} {#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}
DefaultDirName={localappdata}\Programs\SeewoBridge
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=lowest
ArchitecturesAllowed=x64compatible
OutputDir=dist
OutputBaseFilename=SeewoBridge-Setup-{#MyAppVersion}
SetupIconFile=app.ico
UninstallDisplayIcon={app}\app.ico
UninstallDisplayName={#MyAppName}
Compression=lzma2/max
SolidCompression=yes
WizardStyle=modern
CloseApplications=no
RestartApplications=no
VersionInfoVersion=1.0.0.0
VersionInfoProductName={#MyAppName}
VersionInfoDescription={#MyAppName} Windows 安装程序

[Languages]
Name: "chinesesimplified"; MessagesFile: "compiler:Languages\ChineseSimplified.isl"

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式（打开网页面板）"; GroupDescription: "附加任务："
Name: "autostart"; Description: "开机自动启动服务端和托盘登录器"; GroupDescription: "附加任务："
Name: "allowsend"; Description: "允许在网页面板发送留言（ALLOW_SEND=true，每次发送仍需确认）"; GroupDescription: "附加任务："; Flags: unchecked

[Files]
Source: "payload\server\run-local.ps1"; DestDir: "{app}\server"; Flags: ignoreversion
Source: "payload\server\.env.example"; DestDir: "{app}\server"; Flags: ignoreversion
Source: "payload\server\app\*"; DestDir: "{app}\server\app"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "payload\win-login\*"; DestDir: "{app}\win-login"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "payload\tools\WxaStorage.ps1"; DestDir: "{app}\tools"; Flags: ignoreversion
Source: "payload\python\*"; DestDir: "{app}\server\python"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "payload\README.md"; DestDir: "{app}"; Flags: ignoreversion
Source: "Install-SeewoBridge.ps1"; DestDir: "{app}\installer"; Flags: ignoreversion
Source: "Uninstall-SeewoBridge.ps1"; DestDir: "{app}\installer"; Flags: ignoreversion
Source: "Open-Panel.ps1"; DestDir: "{app}\installer"; Flags: ignoreversion
Source: "app.ico"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{group}\打开网页面板"; Filename: "{sys}\WindowsPowerShell\v1.0\powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File ""{app}\installer\Open-Panel.ps1"" -Root ""{app}"""; IconFilename: "{app}\app.ico"
Name: "{group}\卸载 {#MyAppName}"; Filename: "{uninstallexe}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{sys}\WindowsPowerShell\v1.0\powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File ""{app}\installer\Open-Panel.ps1"" -Root ""{app}"""; IconFilename: "{app}\app.ico"; Tasks: desktopicon
Name: "{userstartup}\SeewoBridge Service"; Filename: "{sys}\WindowsPowerShell\v1.0\powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File ""{app}\server\run-local.ps1"" -Start"; WorkingDir: "{app}\server"; Tasks: autostart
Name: "{userstartup}\SeewoBridge Login"; Filename: "{sys}\WindowsPowerShell\v1.0\powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File ""{app}\win-login\SeewoLogin.ps1"""; WorkingDir: "{app}\win-login"; Tasks: autostart

[Run]
Filename: "{sys}\WindowsPowerShell\v1.0\powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -File ""{app}\installer\Install-SeewoBridge.ps1"" -Root ""{app}"" {code:GetInstallArgs}"; StatusMsg: "正在配置并启动希沃桥接服务（约 10 秒）..."; Flags: runhidden waituntilterminated
Filename: "{sys}\WindowsPowerShell\v1.0\powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File ""{app}\installer\Open-Panel.ps1"" -Root ""{app}"""; Description: "打开网页面板"; Flags: postinstall nowait skipifsilent runhidden

[UninstallRun]
Filename: "{sys}\WindowsPowerShell\v1.0\powershell.exe"; Parameters: "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File ""{app}\installer\Uninstall-SeewoBridge.ps1"" -Root ""{app}"""; RunOnceId: "SeewoBridgeUninstall"; Flags: runhidden waituntilterminated

[Code]
function GetInstallArgs(Param: String): String;
begin
  Result := '';
  if WizardIsTaskSelected('allowsend') then
    Result := Result + ' -AllowSend';
end;
