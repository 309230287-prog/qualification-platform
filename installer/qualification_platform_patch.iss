#define MyAppName "资质整理平台"
#define MyAppExeName "QualificationPlatform.exe"
#define MyBaseVersion "0.1.19"
#define MyTargetVersion "0.1.19"
#define MyPatchFilename "资质整理平台-0.1.19-OCR结果自动写回补丁"
#define MyAppId "{9D84C24B-91DD-4C07-A1B3-B7A91C9485F3}"
#define MyUninstallKey "Software\Microsoft\Windows\CurrentVersion\Uninstall\{9D84C24B-91DD-4C07-A1B3-B7A91C9485F3}_is1"

[Setup]
AppId={{9D84C24B-91DD-4C07-A1B3-B7A91C9485F3}
AppName={#MyAppName}
AppVersion={#MyTargetVersion}
AppPublisher={#MyAppName}
DefaultDirName={code:GetInstalledDirectory}
DisableDirPage=yes
UsePreviousAppDir=no
OutputDir=..\release
OutputBaseFilename={#MyPatchFilename}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=admin
UninstallDisplayIcon={app}\{#MyAppExeName}
CloseApplications=force
CloseApplicationsFilter={#MyAppExeName}
RestartApplications=no

[Dirs]
Name: "{app}\工作区"; Flags: uninsneveruninstall

[Files]
Source: "..\dist-patch-0.1.19\QualificationPlatform\QualificationPlatform.exe"; DestDir: "{app}"; Flags: ignoreversion

[Icons]
Name: "{commondesktop}\资质整理平台"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"
Name: "{group}\资质整理平台"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "启动资质整理平台"; Flags: nowait

[Code]
var
  InstalledDirectory: String;
  InstalledVersion: String;

function ReadInstalledValue(const ValueName: String; var Value: String): Boolean;
begin
  Result := RegQueryStringValue(HKLM64, '{#MyUninstallKey}', ValueName, Value);
  if not Result then
    Result := RegQueryStringValue(HKLM32, '{#MyUninstallKey}', ValueName, Value);
  if not Result then
    Result := RegQueryStringValue(HKCU64, '{#MyUninstallKey}', ValueName, Value);
  if not Result then
    Result := RegQueryStringValue(HKCU32, '{#MyUninstallKey}', ValueName, Value);
end;

function DetectInstalledPlatform: Boolean;
begin
  Result := ReadInstalledValue('InstallLocation', InstalledDirectory) and
    ReadInstalledValue('DisplayVersion', InstalledVersion);
  InstalledDirectory := RemoveQuotes(Trim(InstalledDirectory));
  InstalledVersion := Trim(InstalledVersion);
  Result := Result and (InstalledDirectory <> '') and
    FileExists(AddBackslash(InstalledDirectory) + '{#MyAppExeName}');
end;

function InitializeSetup: Boolean;
begin
  Result := False;
  if not DetectInstalledPlatform then
  begin
    MsgBox('没有找到已安装的资质整理平台。本补丁只用于修复 0.1.19。', mbError, MB_OK);
    exit;
  end;

  if CompareText(InstalledVersion, '{#MyBaseVersion}') <> 0 then
  begin
    MsgBox('检测到当前版本为 ' + InstalledVersion + '，本补丁只支持 0.1.19。请使用对应版本的补丁。', mbError, MB_OK);
    exit;
  end;

  Result := True;
end;

function GetInstalledDirectory(Param: String): String;
begin
  Result := InstalledDirectory;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
begin
  Result := '';
  if not DirExists(InstalledDirectory) then
    Result := '安装目录不存在，升级已停止：' + InstalledDirectory;
end;
