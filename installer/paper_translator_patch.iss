; 科研论文双语翻译工具 极轻量增量更新安装包脚本（Inno Setup 6）
; 与完整包一致使用管理员权限，自动定位已安装的 PaperTranslator 目录并仅覆盖 _internal\app_code 业务代码（包体约 1.2 MB）。

#ifndef MyAppVersion
  #define MyAppVersion "1.5.6"
#endif
#ifndef SourceDistDir
  #error Run build_release.py to supply the clean staging directory via SourceDistDir.
#endif
#ifndef MyRuntimeRevision
  #error Run build_release.py to supply MyRuntimeRevision.
#endif
#ifndef OutputDir
  #define OutputDir "..\release_out"
#endif

#define MyAppName "科研论文双语翻译工具"
#define MyAppDirName "PaperTranslator"
#define MyAppExeName "科研论文双语翻译工具.exe"

[Setup]
AppId={{4D8C1E72-9B3A-4F6C-B215-8E7A61C93D04}
AppName={#MyAppName}
AppVersion={#MyAppVersion}
DefaultDirName={autopf}\{#MyAppDirName}
UsePreviousAppDir=yes
DirExistsWarning=no
DisableDirPage=yes
DisableProgramGroupPage=yes
DisableReadyPage=yes
DisableFinishedPage=yes
CreateUninstallRegKey=no
Uninstallable=no
PrivilegesRequired=admin
OutputDir={#OutputDir}
OutputBaseFilename=PaperTranslator-v{#MyAppVersion}-Update
SetupIconFile=..\assets\app_icon.ico
Compression=lzma2/normal
SolidCompression=no
WizardStyle=modern
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
CloseApplications=yes
CloseApplicationsFilter=*.exe,*.dll,*.pyd
RestartApplications=no

[Languages]
Name: "english"; MessagesFile: "compiler:Default.isl"

[Files]
; 仅覆盖外置纯业务源码 _internal\app_code、Zotero 插件与说明文档，无需重传 30 MB 第三方库 PYZ
Source: "{#SourceDistDir}\_internal\app_code\*.py"; DestDir: "{app}\_internal\app_code"; Flags: ignoreversion
Source: "{#SourceDistDir}\_internal\runtime_meta.ini"; DestDir: "{app}\_internal"; Flags: ignoreversion
Source: "{#SourceDistDir}\zotero-plugin\*"; DestDir: "{app}\zotero-plugin"; Flags: ignoreversion recursesubdirs createallsubdirs skipifsourcedoesntexist
Source: "{#SourceDistDir}\使用说明.md"; DestDir: "{app}"; Flags: ignoreversion skipifsourcedoesntexist

[InstallDelete]
; 清理旧版本业务代码残留的 __pycache__，防止旧字节码干扰热加载
Type: filesandordirs; Name: "{app}\_internal\app_code\__pycache__"

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Launch {#MyAppName}"; Flags: nowait postinstall skipifsilent runasoriginaluser

[Code]
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ExeFile: String;
  WorkerFile: String;
  AppCodeConfig: String;
  InternalDir: String;
  MetadataFile, InstalledRevision, InstalledVersion: String;
  CurrentVersion, PatchVersion: Int64;
begin
  Result := '';
  ExeFile := ExpandConstant('{app}\{#MyAppExeName}');
  WorkerFile := ExpandConstant('{app}\_internal\pbt_worker.exe');
  AppCodeConfig := ExpandConstant('{app}\_internal\app_code\config.py');
  InternalDir := ExpandConstant('{app}\_internal');
  if (not FileExists(ExeFile)) or (not FileExists(WorkerFile)) or (not FileExists(AppCodeConfig)) or (not DirExists(InternalDir)) then
  begin
    Result :=
      'Target directory does not contain a compatible PaperTranslator (v1.5.4+) installation:' + #13#10 +
      ExpandConstant('{app}') + #13#10#13#10 +
      'Please download and run the full PaperTranslator-v{#MyAppVersion}-Setup.exe installer instead.';
    Exit;
  end;

  // v1.5.4/v1.5.5 的外置代码布局尚未带有元数据，首次升级沿用上面的布局检查。
  MetadataFile := AddBackslash(InternalDir) + 'runtime_meta.ini';
  if not FileExists(MetadataFile) then
    Exit;
  InstalledRevision := GetIniString('Runtime', 'RuntimeRevision', '', MetadataFile);
  InstalledVersion := GetIniString('Runtime', 'AppVersion', '', MetadataFile);
  if InstalledRevision <> '{#MyRuntimeRevision}' then
    Result := 'Incompatible runtime revision. Please use the full installer.'
  else if (not StrToVersion(InstalledVersion, CurrentVersion)) or
          (not StrToVersion('{#MyAppVersion}', PatchVersion)) then
    Result := 'Invalid runtime version metadata. Please use the full installer.'
  else if ComparePackedVersion(CurrentVersion, PatchVersion) > 0 then
    Result := 'A newer version is already installed. Patch downgrade is not allowed.';
end;
