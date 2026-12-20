; 科研论文双语翻译工具 完整 Windows 安装包脚本（Inno Setup 6）
; 默认安装到 C:\Program Files\PaperTranslator（需要管理员权限），升级自动检测并覆盖旧版；
; 用户配置与术语表固定保存在 %LOCALAPPDATA%\PaperTranslator，覆盖安装绝不丢失个人数据。

#ifndef MyAppVersion
  #define MyAppVersion "1.5.3"
#endif
#ifndef SourceDistDir
  #define SourceDistDir "..\dist\科研论文双语翻译工具"
#endif
#ifndef OutputDir
  #define OutputDir "..\release_out"
#endif

#define MyAppName "科研论文双语翻译工具"
#define MyAppDirName "PaperTranslator"
#define MyAppPublisher "PaperTranslator Contributors"
#define MyAppURL "https://github.com/876679875/PaperTranslator"
#define MyAppExeName "科研论文双语翻译工具.exe"
#define MyAppId "{4D8C1E72-9B3A-4F6C-B215-8E7A61C93D04}"

[Setup]
AppId={{4D8C1E72-9B3A-4F6C-B215-8E7A61C93D04}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
AppVerName={#MyAppName} v{#MyAppVersion}
AppPublisher={#MyAppPublisher}
AppPublisherURL={#MyAppURL}
AppSupportURL={#MyAppURL}/issues
AppUpdatesURL={#MyAppURL}/releases
DefaultDirName={autopf}\{#MyAppDirName}
DefaultGroupName={#MyAppName}
DisableProgramGroupPage=yes
PrivilegesRequired=admin
OutputDir={#OutputDir}
OutputBaseFilename=PaperTranslator-v{#MyAppVersion}-Setup
SetupIconFile=..\assets\app_icon.ico
UninstallDisplayIcon={app}\{#MyAppExeName}
Compression=lzma2/normal
SolidCompression=no
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes
CloseApplicationsFilter=*.exe,*.dll,*.pyd
RestartApplications=no
UsePreviousAppDir=yes

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Tasks]
Name: "desktopicon"; Description: "Create a desktop shortcut"; GroupDescription: "Additional shortcuts:"

[Files]
; 程序本体、运行库与只读预置缓存（严格排除任何用户私有 data\config.json）
Source: "{#SourceDistDir}\*"; DestDir: "{app}"; Excludes: "data\config.json,data\logs\*,data\logs,data\updates\*,data\updates"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Launch {#MyAppName}"; Flags: nowait postinstall skipifsilent runasoriginaluser

[Code]
var
  BackedUpInternalDir: String;
  TargetInternalDir: String;

procedure CurStepChanged(CurStep: TSetupStep);
var
  AppDir, ExeFile, LegacyRootWorker: String;
begin
  AppDir := ExpandConstant('{app}');
  ExeFile := AddBackslash(AppDir) + '{#MyAppExeName}';
  TargetInternalDir := AddBackslash(AppDir) + '_internal';

  if CurStep = ssInstall then
  begin
    BackedUpInternalDir := '';
    // 仅当目标目录确认属于本产品安装目录时，才将旧 _internal 安全改名暂存，防止安装中断导致旧版损坏或误删其他应用目录
    if FileExists(ExeFile) and DirExists(TargetInternalDir) then
    begin
      BackedUpInternalDir := AddBackslash(AppDir) + '_internal.old_backup';
      if DirExists(BackedUpInternalDir) then
        DelTree(BackedUpInternalDir, True, True, True);
      if not RenameFile(TargetInternalDir, BackedUpInternalDir) then
        BackedUpInternalDir := '';
    end;
  end
  else if CurStep = ssPostInstall then
  begin
    // 新版文件已完整写入成功后再删除旧运行库备份与旧版根目录 pbt_worker.exe
    if (BackedUpInternalDir <> '') and DirExists(BackedUpInternalDir) then
      DelTree(BackedUpInternalDir, True, True, True);
    LegacyRootWorker := AddBackslash(AppDir) + 'pbt_worker.exe';
    if FileExists(LegacyRootWorker) then
      DeleteFile(LegacyRootWorker);
  end;
end;
