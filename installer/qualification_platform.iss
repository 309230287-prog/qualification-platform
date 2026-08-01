#define MyAppName "资质整理平台 0.1.21 OCR验证版"
#define MyAppVersion "0.1.21"
#define MyPreviewVersion "0.1.21-ocr-preview.1"
#define MyAppExeName "QualificationPlatform.exe"

[Setup]
AppId={{67F9D0C5-4184-4C8F-9A6B-7B51E9B63C5C}
AppName=资质整理平台 0.1.21 OCR验证版
AppVersion={#MyPreviewVersion}
AppPublisher=资质整理平台
DefaultDirName=D:\资质整理平台-0.1.21-OCR验证版
DefaultGroupName={#MyAppName}
OutputDir=..\release
OutputBaseFilename=资质整理平台-0.1.21-OCR验证版-Setup-{#MyPreviewVersion}
Compression=lzma2
SolidCompression=yes
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
PrivilegesRequired=admin
UninstallDisplayIcon={app}\{#MyAppExeName}

[Dirs]
Name: "{app}\工作区"; Flags: uninsneveruninstall

[Files]
Source: "..\dist\QualificationPlatform\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs; Check: IsNotCDrive

[Icons]
Name: "{commondesktop}\资质整理平台 0.1.21 OCR验证版"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; Check: IsNotCDrive
Name: "{group}\资质整理平台 0.1.21 OCR验证版"; Filename: "{app}\{#MyAppExeName}"; WorkingDir: "{app}"; Check: IsNotCDrive

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "启动资质整理平台 0.1.21 OCR验证版"; Flags: nowait postinstall skipifsilent; Check: IsNotCDrive

[Code]
function IsNotCDrive: Boolean;
begin
  Result := Uppercase(ExtractFileDrive(WizardDirValue)) <> 'C:';
end;

function NextButtonClick(CurPageID: Integer): Boolean;
begin
  Result := True;
  if CurPageID = wpSelectDir then
  begin
    Result := IsNotCDrive;
    if not Result then
      MsgBox('请安装到 D 盘或其他非 C 盘目录。默认目录为 D:\资质整理平台-0.1.21-OCR验证版。', mbError, MB_OK);
  end;
end;
