[Setup]
AppId=IPMediaTool.Windows
AppName=IP Media Tool
AppVersion={#BuildVersion}
DefaultDirName={autopf}\IP Media Tool
DisableDirPage=yes
DisableProgramGroupPage=yes
PrivilegesRequired=admin
ArchitecturesAllowed=x64os
ArchitecturesInstallIn64BitMode=x64os
AppMutex=Local\IPMediaToolDesktopWindow
UninstallDisplayIcon={app}\IP Media Tool.exe
OutputDir={#OutputDirectory}
OutputBaseFilename=Setup
SetupLogging=yes

[Languages]
Name: "uk"; MessagesFile: "compiler:Languages\Ukrainian.isl"

[InstallDelete]
; Remove modules relocated to Windows/src. Legacy copies take precedence on Python's package path.
Type: files; Name: "{app}\src\converter\control\windows_desktop.py"
Type: files; Name: "{app}\src\converter\control\windows_web.py"
Type: files; Name: "{app}\src\converter\hardware\windows_usage.py"
Type: files; Name: "{app}\src\converter\node_sdk\windows_shm.py"
Type: files; Name: "{app}\src\converter\runtime\windows_ipc.py"
Type: files; Name: "{app}\src\converter\runtime\windows_service.py"

[Files]
Source: "{#InstallerScripts}\install-windows-runtime.ps1"; Flags: dontcopy
Source: "{#InstallerScripts}\verify-windows-runtime.py"; Flags: dontcopy
Source: "{#InstallerScripts}\ensure-windows-tls.ps1"; Flags: dontcopy
Source: "{#DesktopPackage}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{commonprograms}\IP Media Tool"; Filename: "{app}\IP Media Tool.exe"; WorkingDir: "{app}"

[Code]
{ Verify the installed runtime and install any missing components before replacing application files. }
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ExitCode: Integer;
  LogPath: String;
  ArchivePath: String;
begin
  Result := '';
  LogPath := ExpandConstant('{log}');
  ArchivePath := ExpandConstant('{src}\windows-runtime-x64.zip');
  WizardForm.StatusLabel.Caption := 'Встановлення і перевірка медіакомпонентів…';
  try
    ExtractTemporaryFile('install-windows-runtime.ps1');
    ExtractTemporaryFile('verify-windows-runtime.py');
    ExtractTemporaryFile('ensure-windows-tls.ps1');
    if not ExecAndLogOutput(
      ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'),
      '-NoProfile -NonInteractive -ExecutionPolicy Bypass -File "' +
        ExpandConstant('{tmp}\install-windows-runtime.ps1') + '" -Archive "' + ArchivePath + '"',
      ExpandConstant('{tmp}'), SW_HIDE, ewWaitUntilTerminated, ExitCode, nil) then
      Result := 'Не вдалося запустити встановлення медіакомпонентів. ' + SysErrorMessage(ExitCode)
    else if ExitCode = 20 then
      Result := 'На комп’ютері бракує компонентів рантайму. Покладіть windows-runtime-x64.zip поруч із Setup.exe та повторіть встановлення.'
    else if ExitCode <> 0 then
      Result := 'Не вдалося підготувати медіакомпоненти або профіль Windows. Код: ' + IntToStr(ExitCode) + '.';
  except
    Result := GetExceptionMessage;
  end;
  if Result <> '' then
    Result := Result + #13#10 + 'Журнал: ' + LogPath;
end;

{ Direct users to the ordinary, unelevated application launch after setup. }
procedure CurPageChanged(CurPageID: Integer);
begin
  if CurPageID = wpFinished then
    WizardForm.FinishedLabel.Caption := 'Відкрийте IP Media Tool у меню «Пуск».';
end;
