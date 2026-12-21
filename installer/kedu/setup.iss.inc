#define VersionHandle FileOpen(SourcePath + "..\..\app\VERSION")
#define BiuroVersion Trim(FileRead(VersionHandle))
#expr FileClose(VersionHandle)

[Setup]
AppId={#KeduOutput}
AppName={#KeduProduct}
AppVersion={#BiuroVersion}
AppPublisher=Biuro
OutputDir=output
OutputBaseFilename={#KeduOutput}
WizardStyle=modern
ArchitecturesAllowed=x64os
ArchitecturesInstallIn64BitMode=x64os
DisableProgramGroupPage=yes
RestartApplications=no
SetupLogging=yes
Uninstallable=no
#ifdef KeduEnova
PrivilegesRequired=admin
CreateAppDir=no
#else
PrivilegesRequired=lowest
DefaultDirName={localappdata}\BiuroKeduPlatnik
DisableDirPage=no
AllowUNCPath=no
#endif

[Languages]
Name: "polish"; MessagesFile: "compiler:Languages\Polish.isl"

[Files]
Source: "KeduPanel.Install.ps1"; Flags: dontcopy
Source: "Open-KeduPanel.ps1"; Flags: dontcopy
#ifdef KeduEnova
Source: "Install-EnovaKedu.ps1"; Flags: dontcopy
Source: "..\..\addons\enova\bin\Release\Biuro.Kedu.dll"; Flags: dontcopy
#else
Source: "Install-PlatnikKedu.ps1"; Flags: dontcopy
Source: "..\..\dist\Biuro-KeduInbox.exe"; Flags: dontcopy
Source: "..\..\dist\PlatnikWizardCapture.exe"; DestDir: "{app}\program"; Flags: ignoreversion

[Icons]
Name: "{userprograms}\Biuro KEDU - diagnostyka Płatnika"; Filename: "{app}\program\PlatnikWizardCapture.exe"
#endif

[Code]
var
  SettingsPage: TInputQueryWizardPage;
  ProgramIndex: Integer;
#ifdef KeduEnova
  AddonsPage: TInputDirWizardPage;
#endif

procedure InitializeWizard;
var
  PreviousPage: Integer;
begin
  PreviousPage := wpSelectDir;
#ifdef KeduEnova
  AddonsPage := CreateInputDirPage(PreviousPage, 'Dodatki enova365',
    'Wybierz katalog dodatków używany przez enova365 i Harmonogram Zadań.',
    '', False, '');
  AddonsPage.Add('Katalog dodatków enova365:');
  AddonsPage.Values[0] := ExpandConstant('{param:ADDONSDIR|}');
  PreviousPage := AddonsPage.ID;
#endif
  { SMB access can be granted to a different Windows account than the installer. }
  SettingsPage := CreateInputQueryPage(PreviousPage, 'Ustawienia KEDU',
    'Podaj pełną ścieżkę do wspólnego katalogu KEDU.', '');
  SettingsPage.Add('Udział KEDU, np. \\serwer\KEDU:', False);
  SettingsPage.Values[0] := ExpandConstant('{param:SHARE|}');
#ifdef KeduEnova
  if (SettingsPage.Values[0] = '') and not WizardSilent then
    SettingsPage.Values[0] := GetEnv('BIURO_KEDU_SHARE');
  SettingsPage.Add('Nazwa usługi Harmonogramu Zadań (opcjonalnie):', False);
  SettingsPage.Values[1] := ExpandConstant('{param:SCHEDULERSERVICE|}');
#endif
  ProgramIndex := SettingsPage.Add('Ścieżka do programu operatora (.exe, opcjonalnie):', False);
  SettingsPage.Values[ProgramIndex] := ExpandConstant('{param:OPERATORPROGRAM|}');
end;

function SafeValue(const Value: String): Boolean;
begin
  Result := (Pos('"', Value) = 0) and (Pos(#13, Value) = 0) and (Pos(#10, Value) = 0);
end;

function FullPath(const Value: String): Boolean;
var
  HostAndShare, ShareName, Drive: String;
  Slash: Integer;
begin
  Result := False;
  if not SafeValue(Value) then
    Exit;
  if Copy(Value, 1, 2) = '\\' then
  begin
    HostAndShare := Copy(Value, 3, Length(Value));
    Slash := Pos('\', HostAndShare);
    if (Slash <= 1) or (Copy(HostAndShare, 1, Slash - 1) = '?') or
       (Copy(HostAndShare, 1, Slash - 1) = '.') then
      Exit;
    ShareName := Copy(HostAndShare, Slash + 1, Length(HostAndShare));
    Slash := Pos('\', ShareName);
    if Slash > 0 then
      ShareName := Copy(ShareName, 1, Slash - 1);
    Result := (ShareName <> '') and (ShareName <> '.') and (ShareName <> '..');
  end
  else
  begin
    Drive := Uppercase(Copy(Value, 1, 1));
    Result := (Length(Value) >= 3) and (Drive >= 'A') and (Drive <= 'Z') and
      ((Copy(Value, 2, 2) = ':\') or (Copy(Value, 2, 2) = ':/'));
  end;
end;

function OperatorProgram: String;
begin
  Result := Trim(SettingsPage.Values[ProgramIndex]);
end;

function InstallPathError: String;
begin
  Result := '';
#ifdef KeduEnova
  if not FullPath(Trim(AddonsPage.Values[0])) or not DirExists(Trim(AddonsPage.Values[0])) then
    Result := 'Wskaż istniejący katalog dodatków używany przez enova365 i Harmonogram Zadań.';
#else
  if not FullPath(WizardDirValue) then
    Result := 'Wskaż pełną ścieżkę lokalnej skrzynki KEDU.';
#endif
end;

function SettingsError: String;
var
  ProgramPath: String;
begin
  Result := '';
  if not FullPath(Trim(SettingsPage.Values[0])) then
  begin
    Result := 'Podaj pełną ścieżkę do udziału KEDU, np. \\serwer\KEDU.';
    Exit;
  end;
#ifdef KeduEnova
  if not SafeValue(Trim(SettingsPage.Values[1])) then
  begin
    Result := 'Podaj prawidłową nazwę usługi Harmonogramu Zadań.';
    Exit;
  end;
#endif
  ProgramPath := OperatorProgram;
  if (ProgramPath <> '') and (not FullPath(ProgramPath) or
    (CompareText(ExtractFileExt(ProgramPath), '.exe') <> 0) or not FileExists(ProgramPath)) then
    Result := 'Wskaż istniejący plik EXE programu operatora lub pozostaw pole puste.';
end;

function NextButtonClick(CurPageID: Integer): Boolean;
var
  Problem: String;
begin
  if WizardSilent then
  begin
    Result := True;
    Exit;
  end;
  Problem := '';
#ifdef KeduEnova
  if CurPageID = AddonsPage.ID then
    Problem := InstallPathError;
#endif
  if CurPageID = SettingsPage.ID then
    Problem := SettingsError;
  Result := Problem = '';
  if not Result then
    MsgBox(Problem, mbError, MB_OK);
end;

function QuotedArgument(const Value: String): String;
var
  I: Integer;
begin
  { All user values reject embedded quotes. Double trailing backslashes before the closing quote. }
  I := Length(Value);
  while I > 0 do
  begin
    if Value[I] <> '\' then
      Break;
    I := I - 1;
  end;
  Result := '"' + Value + Copy(Value, I + 1, Length(Value)) + '"';
end;

function PrepareToInstall(var NeedsRestart: Boolean): String;
var
  Script, Arguments, Detail: String;
  ExitCode, I: Integer;
  Output: TExecOutput;
begin
  Result := InstallPathError;
  if Result = '' then
    Result := SettingsError;
  if Result <> '' then
    Exit;

  ExtractTemporaryFile('KeduPanel.Install.ps1');
  ExtractTemporaryFile('Open-KeduPanel.ps1');
#ifdef KeduEnova
  ExtractTemporaryFile('Biuro.Kedu.dll');
  Script := 'Install-EnovaKedu.ps1';
  Arguments := ' -AddonsDirectory ' + QuotedArgument(Trim(AddonsPage.Values[0]));
  if Trim(SettingsPage.Values[1]) <> '' then
    Arguments := Arguments + ' -SchedulerService ' + QuotedArgument(Trim(SettingsPage.Values[1]));
#else
  ExtractTemporaryFile('Biuro-KeduInbox.exe');
  Script := 'Install-PlatnikKedu.ps1';
  Arguments := ' -LocalDirectory ' + QuotedArgument(WizardDirValue);
#endif
  ExtractTemporaryFile(Script);
  Arguments := '-NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File ' +
    QuotedArgument(ExpandConstant('{tmp}\') + Script) + Arguments +
    ' -Share ' + QuotedArgument(Trim(SettingsPage.Values[0]));
  if OperatorProgram <> '' then
    Arguments := Arguments + ' -OperatorProgram ' + QuotedArgument(OperatorProgram);

  if not ExecAndCaptureOutput(ExpandConstant('{sys}\WindowsPowerShell\v1.0\powershell.exe'),
    Arguments, ExpandConstant('{tmp}'), SW_SHOWNORMAL, ewWaitUntilTerminated, ExitCode, Output) then
  begin
    Result := 'Nie udało się uruchomić konfiguracji KEDU. ' + SysErrorMessage(ExitCode);
    Exit;
  end;
  for I := 0 to GetArrayLength(Output.StdOut) - 1 do
    Log(Output.StdOut[I]);
  Detail := '';
  for I := 0 to GetArrayLength(Output.StdErr) - 1 do
  begin
    Log(Output.StdErr[I]);
    if Detail = '' then
      Detail := Trim(Output.StdErr[I]);
  end;
  if ExitCode <> 0 then
  begin
    Result := Format('Konfiguracja KEDU nie powiodła się (kod %d).', [ExitCode]);
    if Detail <> '' then
      Result := Result + #13#10 + Copy(Detail, 1, 300);
    Result := Result + #13#10 + 'Dziennik instalacji: ' + ExpandConstant('{log}');
  end;
end;
