; 科研论文双语翻译工具 完整 Windows 安装包脚本（Inno Setup 6）
; 默认安装到 C:\Program Files\PaperTranslator（需要管理员权限），升级自动检测并覆盖旧版；
; 用户配置与术语表固定保存在 %LOCALAPPDATA%\PaperTranslator，覆盖安装绝不丢失个人数据。

#ifndef MyAppVersion
  #define MyAppVersion "1.5.6"
#endif
#ifndef SourceDistDir
  #error Run build_release.py to supply the clean staging directory via SourceDistDir.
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
Source: "{#SourceDistDir}\*"; DestDir: "{app}"; Excludes: "data\config.json,data\history.db*,data\*.corrupt*,data\*.log,data\engine_home\*,data\engine_home,data\logs\*,data\logs,data\updates\*,data\updates"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{autoprograms}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\{#MyAppExeName}"
Name: "{autodesktop}\{#MyAppName}"; Filename: "{app}\{#MyAppExeName}"; IconFilename: "{app}\{#MyAppExeName}"; Tasks: desktopicon

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Launch {#MyAppName}"; Check: RuntimeComplete; Flags: nowait postinstall skipifsilent runasoriginaluser

[Code]
var
  BackedUpInternalDir: String;
  TargetInternalDir: String;
  InstallSucceeded: Boolean;

function UnusedSibling(const Prefix: String): String;
var
  Base: String;
  Counter: Integer;
begin
  Base := Prefix + GetDateTimeString('yyyymmddhhnnss', #0, #0) + '.';
  Counter := 0;
  repeat
    Result := Base + IntToStr(Counter);
    Counter := Counter + 1;
  until (not DirExists(Result)) and (not FileExists(Result));
end;

procedure StopInstall(const Reason: String);
begin
  Log(Reason);
  SuppressibleMsgBox(Reason, mbError, MB_OK, IDOK);
  Abort;
end;

function RuntimeComplete: Boolean;
var
  InternalDir: String;
begin
  InternalDir := ExpandConstant('{app}\_internal');
  Result :=
    FileExists(ExpandConstant('{app}\{#MyAppExeName}')) and
    FileExists(InternalDir + '\pbt_worker.exe') and
    FileExists(InternalDir + '\build_meta.json') and
    (GetIniString('Runtime', 'AppVersion', '', InternalDir + '\runtime_meta.ini') = '{#MyAppVersion}');
  // 编译时从 staging 生成逐模块检查，避免用户跳过某个文件后误删可用备份。
#define ModuleHandle
#define ModuleFound
#define ModuleMask SourceDistDir + "\_internal\app_code\*.py"
#sub CheckModule
  if not FileExists(InternalDir + '\app_code\{#StringChange(FindGetFileName(ModuleHandle), "'", "''")}') then
    Result := False;
#endsub
#for {ModuleHandle = ModuleFound = FindFirst(ModuleMask, faReadOnly | faArchive); ModuleFound; ModuleFound = FindNext(ModuleHandle)} CheckModule
#if ModuleHandle
  #call FindClose(ModuleHandle)
#else
  #error Missing app_code modules in staging.
#endif
end;

function GetCustomSetupExitCode: Integer;
begin
  Result := 0;
  if not RuntimeComplete then
    Result := 1;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  AppDir, BackupDir, LegacyRootWorker: String;
begin
  AppDir := ExpandConstant('{app}');
  if CurStep = ssInstall then
  begin
    InstallSucceeded := False;
    TargetInternalDir := AddBackslash(AppDir) + '_internal';
    if DirExists(TargetInternalDir) then
    begin
      if not FileExists(AddBackslash(AppDir) + '{#MyAppExeName}') then
        StopInstall('Unknown _internal directory. Please select an empty installation directory.');
      BackupDir := UnusedSibling(TargetInternalDir + '.old_backup.');
      if not RenameFile(TargetInternalDir, BackupDir) then
        StopInstall('Cannot back up the existing runtime. Close PaperTranslator and retry.');
      // 只登记本次确实移动成功的目录，不接管历史备份。
      BackedUpInternalDir := BackupDir;
    end;
  end
  else if CurStep = ssDone then
  begin
    InstallSucceeded := RuntimeComplete;
    if not InstallSucceeded then
    begin
      Log('New runtime incomplete. Retaining the previous runtime.');
      Exit;
    end;
    if (BackedUpInternalDir <> '') and DirExists(BackedUpInternalDir) then
      DelTree(BackedUpInternalDir, True, True, True);
    LegacyRootWorker := AddBackslash(AppDir) + 'pbt_worker.exe';
    if FileExists(LegacyRootWorker) then
      DeleteFile(LegacyRootWorker);
  end;
end;

procedure DeinitializeSetup;
var
  PartialDir: String;
begin
  if InstallSucceeded or (BackedUpInternalDir = '') or (not DirExists(BackedUpInternalDir)) then
    Exit;
  // 先整体移走未完成的目录，禁止将旧文件合并进残缺的新运行库。
  if DirExists(TargetInternalDir) then
  begin
    PartialDir := UnusedSibling(TargetInternalDir + '.incomplete.');
    if not RenameFile(TargetInternalDir, PartialDir) then
    begin
      Log('Cannot move incomplete runtime. Backup retained at ' + BackedUpInternalDir);
      Exit;
    end;
  end;
  if not RenameFile(BackedUpInternalDir, TargetInternalDir) then
    Log('Cannot restore runtime. Backup retained at ' + BackedUpInternalDir);
end;
