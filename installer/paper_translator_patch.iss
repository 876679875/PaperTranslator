; 科研论文双语翻译工具 轻量增量更新安装包脚本（Inno Setup 6）
; 与完整包一致使用管理员权限，自动定位已安装的 PaperTranslator 目录并同时覆盖主程序与翻译子进程。

#ifndef MyAppVersion
  #define MyAppVersion "1.5.2"
#endif
#ifndef SourceDistDir
  #define SourceDistDir "..\dist\科研论文双语翻译工具"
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
; 同时覆盖 GUI 主程序与 _internal\pbt_worker.exe 翻译核心，外加轻量插件与说明文档
Source: "{#SourceDistDir}\{#MyAppExeName}"; DestDir: "{app}"; Flags: ignoreversion
Source: "{#SourceDistDir}\_internal\pbt_worker.exe"; DestDir: "{app}\_internal"; Flags: ignoreversion
Source: "{#SourceDistDir}\zotero-plugin\*"; DestDir: "{app}\zotero-plugin"; Flags: ignoreversion recursesubdirs createallsubdirs skipifsourcedoesntexist
Source: "{#SourceDistDir}\使用说明.md"; DestDir: "{app}"; Flags: ignoreversion skipifsourcedoesntexist

[Run]
Filename: "{app}\{#MyAppExeName}"; Description: "Launch {#MyAppName}"; Flags: nowait postinstall skipifsilent runasoriginaluser

[Code]
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ExeFile: String;
  WorkerFile: String;
  InternalDir: String;
begin
  Result := '';
  ExeFile := ExpandConstant('{app}\{#MyAppExeName}');
  WorkerFile := ExpandConstant('{app}\_internal\pbt_worker.exe');
  InternalDir := ExpandConstant('{app}\_internal');
  if (not FileExists(ExeFile)) or (not FileExists(WorkerFile)) or (not DirExists(InternalDir)) then
  begin
    Result :=
      'Target directory does not contain an existing PaperTranslator installation:' + #13#10 +
      ExpandConstant('{app}') + #13#10#13#10 +
      'Please download and run the full PaperTranslator-v{#MyAppVersion}-Setup.exe installer instead.';
  end;
end;
