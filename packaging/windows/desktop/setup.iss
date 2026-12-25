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

[Files]
Source: "{#InstallerScripts}\install-windows-runtime.ps1"; Flags: dontcopy
Source: "{#InstallerScripts}\verify-windows-runtime.py"; Flags: dontcopy
Source: "{#InstallerScripts}\ensure-windows-tls.ps1"; Flags: dontcopy
Source: "{#DesktopPackage}\*"; DestDir: "{app}"; Flags: ignoreversion recursesubdirs createallsubdirs

[Icons]
Name: "{commonprograms}\IP Media Tool"; Filename: "{app}\IP Media Tool.exe"; WorkingDir: "{app}"

[Code]
{ Verify and install the runtime from the setup folder before replacing application files. }
function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  ExitCode: Integer;
  LogPath: String;
  ArchivePath: String;
begin
  Result := '';
  LogPath := ExpandConstant('{log}');
  ArchivePath := ExpandConstant('{src}\windows-runtime-x64.zip');
  if not FileExists(ArchivePath) then
  begin
    Result := 'Поруч із Setup.exe має бути windows-runtime-x64.zip. Розпакуйте весь інсталяційний комплект в одну папку.';
    Exit;
  end;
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
