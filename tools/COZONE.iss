; Compile with tools\build_installer.ps1. Keep this AppId stable across versions
; and same-version repairs so the per-user uninstaller stays registered once.
#ifndef CozoneVersion
  #define CozoneVersion "1.10.0"
#endif
#ifndef CozoneOutput
  #ifdef OutputDir
    #define CozoneOutput OutputDir
  #else
    #define CozoneOutput "Output"
  #endif
#endif
#ifndef CozoneBundle
  #ifdef DistDir
    #define CozoneBundle DistDir
  #endif
#endif
#ifndef CozoneLanguage
  #define CozoneLanguage "ChineseSimplified.isl"
#endif
#ifndef CozoneSources
  #ifdef NativeSourceZip
    #define CozoneSources NativeSourceZip
  #else
    #define CozoneSources ""
  #endif
#endif
#define CozoneVerSlug StringChange(CozoneVersion, ".", "")

[Setup]
AppId=COZONE.Desktop.Win64
AppName=COZONE
AppVersion={#CozoneVersion}
AppVerName=COZONE {#CozoneVersion}
AppPublisher=COZONE
VersionInfoVersion={#CozoneVersion}.0
VersionInfoDescription=COZONE 安装向导
VersionInfoProductName=COZONE
SetupIconFile=..\assets\cozone.ico
UninstallDisplayIcon={app}\COZONE.exe
UninstallDisplayName=COZONE {#CozoneVersion}
OutputDir={#CozoneOutput}
OutputBaseFilename=COZONE-Setup-win64-v{#CozoneVersion}
DefaultDirName={localappdata}\Programs\COZONE
DefaultGroupName=COZONE
PrivilegesRequired=lowest
PrivilegesRequiredOverridesAllowed=commandline
UsePreviousPrivileges=no
ArchitecturesAllowed=x64compatible
ArchitecturesInstallIn64BitMode=x64compatible
WizardStyle=modern
DisableWelcomePage=no
DisableDirPage=no
DisableProgramGroupPage=yes
DisableReadyPage=no
DirExistsWarning=no
UsePreviousAppDir=yes
Compression=lzma2/ultra64
SolidCompression=yes
LZMADictionarySize=65536
LZMAUseSeparateProcess=yes
LZMANumBlockThreads=4
CloseApplications=force
CloseApplicationsFilter=*.exe,*.dll,*.pyd,*.chm
RestartApplications=no
SetupMutex=Local\COZONE.Desktop.Win64.Setup

[Languages]
Name: "zhcn"; MessagesFile: "{#CozoneLanguage}"

[Messages]
WelcomeLabel1=欢迎安装 COZONE
WelcomeLabel2=本向导将为当前用户安装 COZONE {#CozoneVersion}。%n%n如果已经装过 COZONE，请先从系统托盘退出应用，再选择原安装目录。安装会保留您的个人设置、书架、自定义源与下载记录。%n%n安装后可在应用内检查更新。
FinishedLabel=COZONE 已安装完成。您可以从桌面或开始菜单打开应用。

[Tasks]
Name: "desktopicon"; Description: "创建桌面快捷方式「COZONE 最新版」"; GroupDescription: "快捷方式"

[InstallDelete]
; Clean product-owned upgrade residue (e.g. legacy opengl32sw.dll & stale Qt plugins) before
; extracting fresh files. Never recursively clean {app} and never touch %APPDATA%\COZONE or
; %LOCALAPPDATA%\COZONE.
Type: filesandordirs; Name: "{app}\_internal"
Type: files; Name: "{app}\docs\v*-external-test.md"
Type: files; Name: "{app}\OmniGrab-native-sources-*.zip"

[Files]
; Only product-owned files are replaced/uninstalled. Never recursively clean {app}
; and never touch %APPDATA%\COZONE or %LOCALAPPDATA%\COZONE.
; Already-compressed / high-entropy assets are stored with nocompression below so they do not pollute the 64 MB LZMA2 dictionary.
Source: "{#CozoneBundle}\*"; Excludes: "\NOTICE,\docs\v*-external-test.md,\_internal\cozone\resources\p5_cover_mask.bin,\_internal\cozone\resources\famelack_catalog.json.xz"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs
Source: "{#CozoneBundle}\docs\v{#CozoneVerSlug}-external-test.md"; DestDir: "{app}\docs"; Flags: ignoreversion skipifsourcedoesntexist
Source: "{#CozoneBundle}\_internal\cozone\resources\p5_cover_mask.bin"; DestDir: "{app}\_internal\cozone\resources"; Flags: ignoreversion nocompression skipifsourcedoesntexist
Source: "{#CozoneBundle}\_internal\cozone\resources\famelack_catalog.json.xz"; DestDir: "{app}\_internal\cozone\resources"; Flags: ignoreversion nocompression skipifsourcedoesntexist
Source: "..\NOTICE"; DestDir: "{app}"; Flags: ignoreversion
#if CozoneSources != ""
; Keep this GPL source companion strictly as the final [Files] entry so lzma2/ultra64 solid
; compression deduplicates its ZIP_STORED Go vendor tree while keeping extracted SHA-256 identical.
Source: "{#CozoneSources}"; DestDir: "{app}\licenses"; DestName: "OmniGrab-native-sources-v0.26.0.zip"; Flags: ignoreversion
#endif

[Icons]
Name: "{userprograms}\COZONE"; Filename: "{app}\COZONE.exe"; WorkingDir: "{app}"; IconFilename: "{app}\COZONE.exe"
Name: "{userdesktop}\COZONE 最新版"; Filename: "{app}\COZONE.exe"; WorkingDir: "{app}"; IconFilename: "{app}\COZONE.exe"; Comment: "COZONE 最新版"; Tasks: desktopicon

[Run]
Filename: "{app}\COZONE.exe"; WorkingDir: "{app}"; Description: "启动 COZONE"; Flags: postinstall nowait skipifsilent; Check: OfferLaunch
Filename: "{app}\COZONE.exe"; WorkingDir: "{app}"; Flags: nowait; Check: IsAutoUpdateMode

[Code]
const
  SYNCHRONIZE = $00100000;
  WAIT_OBJECT_0 = $00000000;
  WAIT_TIMEOUT = $00000102;
  ERROR_INVALID_PARAMETER = 87;
  GENERIC_WRITE = $40000000;
  OPEN_EXISTING = 3;
  INVALID_HANDLE_VALUE = -1;
  WAIT_PID_MAX_TICKS = 120;      { 120 * 250ms = 30s bounded wait }
  WAIT_PID_TICK_MS = 250;
  FILE_LOCK_RETRY_TICKS = 20;    { 20 * 250ms = 5s settle after exit }

var
  WaitProgressPage: TOutputProgressWizardPage;

function OpenProcess(Access: Cardinal; InheritHandle: Boolean; PID: Cardinal): Integer;
  external 'OpenProcess@kernel32.dll stdcall';
function WaitForSingleObject(Handle: Integer; Milliseconds: Cardinal): Cardinal;
  external 'WaitForSingleObject@kernel32.dll stdcall';
function CloseHandle(Handle: Integer): Boolean;
  external 'CloseHandle@kernel32.dll stdcall';
function OpenExistingFile(Name: String; Access, Sharing, Security, Creation, Attributes, Template: Cardinal): Integer;
  external 'CreateFileW@kernel32.dll stdcall';

function HasOption(const Value: String): Boolean;
var
  I: Integer;
begin
  Result := True;
  for I := 1 to ParamCount do
    if CompareText(ParamStr(I), Value) = 0 then Exit;
  Result := False;
end;

function OfferLaunch: Boolean;
begin
  Result := not HasOption('/UPDATE') and not HasOption('/NOAUTOSTART');
end;

function IsAutoUpdateMode: Boolean;
begin
  Result := HasOption('/UPDATE') and not HasOption('/NOAUTOSTART');
end;

function InitializeSetup: Boolean;
begin
  Result := not IsAdminInstallMode;
  if not Result then
    SuppressibleMsgBox('COZONE 仅支持为当前用户安装，请使用 /CURRENTUSER。', mbError, MB_OK, IDOK);
end;

procedure InitializeWizard;
begin
  WaitProgressPage := CreateOutputProgressPage('正在准备更新', '等待 COZONE 保存任务并退出...');
end;

function WaitForOldProcess: String;
var
  RawPID: String;
  PID, Handle, Tick: Integer;
  Status: Cardinal;
  Shown: Boolean;
begin
  Result := '';
  RawPID := Trim(ExpandConstant('{param:WAITPID|}'));
  if RawPID = '' then Exit;
  PID := StrToIntDef(RawPID, 0);
  if PID <= 0 then begin
    Result := '更新请求中的进程编号无效。请退出应用后手动运行安装程序。';
    Exit;
  end;

  { Request SYNCHRONIZE only. An already-exited PID returns ERROR_INVALID_PARAMETER (87). }
  Handle := OpenProcess(SYNCHRONIZE, False, Cardinal(PID));
  if Handle = 0 then begin
    if DLLGetLastError <> ERROR_INVALID_PARAMETER then
      Result := '无法确认旧版本是否已退出。请退出 COZONE 后重新安装。';
    Exit;
  end;

  Shown := False;
  try
    if (WaitProgressPage <> nil) and (not WizardSilent) then begin
      WaitProgressPage.SetText('正在等待旧版 COZONE 退出...', '');
      WaitProgressPage.SetProgress(0, WAIT_PID_MAX_TICKS);
      WaitProgressPage.Show;
      Shown := True;
    end;
    try
      for Tick := 1 to WAIT_PID_MAX_TICKS do begin
        Status := WaitForSingleObject(Handle, WAIT_PID_TICK_MS);
        if Status = WAIT_OBJECT_0 then begin
          Sleep(200);
          Exit;
        end;
        if Status <> WAIT_TIMEOUT then Break;
        if Shown then
          WaitProgressPage.SetProgress(Tick, WAIT_PID_MAX_TICKS);
      end;
      Result := 'COZONE 尚未正常退出。请检查并退出旧版本后重试。';
    finally
      if Shown then
        WaitProgressPage.Hide;
    end;
  finally
    CloseHandle(Handle);
  end;
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ProgramPath: String;
  Handle, Tick: Integer;
begin
  Result := WaitForOldProcess;
  if Result <> '' then Exit;

  ProgramPath := ExpandConstant('{app}\COZONE.exe');
  if not FileExists(ProgramPath) then Exit;

  { Probe for a still-running or read-only binary before touching any files.
    GENERIC_WRITE + OPEN_EXISTING never truncates the existing executable. }
  for Tick := 1 to FILE_LOCK_RETRY_TICKS do begin
    Handle := OpenExistingFile(ProgramPath, GENERIC_WRITE, 0, 0, OPEN_EXISTING, 0, 0);
    if Handle <> INVALID_HANDLE_VALUE then begin
      CloseHandle(Handle);
      Exit;
    end;
    Sleep(250);
  end;
  Result := 'COZONE 正在使用中或目录不可写。请从系统托盘退出 COZONE 并检查目录权限，然后重试。';
end;

procedure BackupPreservedFile(const FileName: String);
var
  SrcPath, TmpPath: String;
begin
  SrcPath := ExpandConstant('{app}\' + FileName);
  TmpPath := ExpandConstant('{tmp}\cozone_keep_' + FileName);
  if FileExists(SrcPath) then
    CopyFile(SrcPath, TmpPath, False);
end;

procedure RestorePreservedFile(const FileName: String);
var
  DstPath, TmpPath: String;
begin
  TmpPath := ExpandConstant('{tmp}\cozone_keep_' + FileName);
  DstPath := ExpandConstant('{app}\' + FileName);
  if FileExists(TmpPath) then begin
    if CopyFile(TmpPath, DstPath, False) then
      DeleteFile(TmpPath);
  end;
end;

procedure CurStepChanged(CurStep: TSetupStep);
var
  AppAggPath, KeepAggPath: String;
begin
  if CurStep = ssInstall then begin
    { Preserve user custom sources before overwriting installed files. }
    AppAggPath := ExpandConstant('{app}\aggregation_sources.json');
    KeepAggPath := ExpandConstant('{tmp}\cozone_keep_aggregation_sources.json');
    if FileExists(AppAggPath) then
      CopyFile(AppAggPath, KeepAggPath, False);
    BackupPreservedFile('cinema_sources.json');
    BackupPreservedFile('resource_sources.json');
    BackupPreservedFile('vhub_sources.json');
    BackupPreservedFile('vhub_modules.json');
    BackupPreservedFile('netdisk_sources.json');
    BackupPreservedFile('custom_sources.json');
  end else if CurStep = ssPostInstall then begin
    { Restore preserved user custom sources after file copy completes. }
    KeepAggPath := ExpandConstant('{tmp}\cozone_keep_aggregation_sources.json');
    AppAggPath := ExpandConstant('{app}\aggregation_sources.json');
    if FileExists(KeepAggPath) then begin
      if CopyFile(KeepAggPath, AppAggPath, False) then
        DeleteFile(KeepAggPath);
    end;
    RestorePreservedFile('cinema_sources.json');
    RestorePreservedFile('resource_sources.json');
    RestorePreservedFile('vhub_sources.json');
    RestorePreservedFile('vhub_modules.json');
    RestorePreservedFile('netdisk_sources.json');
    RestorePreservedFile('custom_sources.json');
  end;
end;
