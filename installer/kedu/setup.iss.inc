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
  PathsPage: TInputDirWizardPage;
  OptionsPage: TInputQueryWizardPage;

procedure InitializeWizard;
begin
  PathsPage := CreateInputDirPage(wpSelectDir, 'Ścieżki KEDU',
    'Wskaż katalogi używane do przekazywania plików KEDU.',
    'Podaj pełną ścieżkę, np. \\serwer\KEDU.', False, '');
  PathsPage.Add('Udział KEDU:');
  PathsPage.Values[0] := ExpandConstant('{param:SHARE|}');
  OptionsPage := CreateInputQueryPage(PathsPage.ID, 'Ustawienia opcjonalne',
    'Możesz pozostawić te pola puste.', '');
#ifdef KeduEnova
  if (PathsPage.Values[0] = '') and not WizardSilent then
    PathsPage.Values[0] := GetEnv('BIURO_KEDU_SHARE');
  PathsPage.Add('Katalog dodatków enova365:');
  PathsPage.Values[1] := ExpandConstant('{param:ADDONSDIR|}');
  OptionsPage.Add('Nazwa usługi Harmonogramu Zadań:', False);
  OptionsPage.Values[0] := ExpandConstant('{param:SCHEDULERSERVICE|}');
#endif
  OptionsPage.Add('Pełna ścieżka do programu operatora (.exe):', False);
#ifdef KeduEnova
  OptionsPage.Values[1] := ExpandConstant('{param:OPERATORPROGRAM|}');
#else
  OptionsPage.Values[0] := ExpandConstant('{param:OPERATORPROGRAM|}');
#endif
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
#ifdef KeduEnova
  Result := Trim(OptionsPage.Values[1]);
#else
  Result := Trim(OptionsPage.Values[0]);
#endif
end;

function PathsError: String;
begin
  Result := '';
  if not FullPath(Trim(PathsPage.Values[0])) then
    Result := 'Podaj pełną ścieżkę do udziału KEDU, np. \\serwer\KEDU.';
#ifdef KeduEnova
  if (Result = '') and
    (not FullPath(Trim(PathsPage.Values[1])) or not DirExists(Trim(PathsPage.Values[1]))) then
    Result := 'Wskaż istniejący katalog dodatków używany przez enova365 i Harmonogram Zadań.';
#else
  if (Result = '') and not FullPath(WizardDirValue) then
    Result := 'Wskaż pełną ścieżkę lokalnej skrzynki KEDU.';
#endif
end;

function OptionsError: String;
var
  ProgramPath: String;
begin
  Result := '';
#ifdef KeduEnova
  if not SafeValue(Trim(OptionsPage.Values[0])) then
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
  if CurPageID = PathsPage.ID then
    Problem := PathsError;
  if CurPageID = OptionsPage.ID then
    Problem := OptionsError;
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
  Result := PathsError;
  if Result = '' then
    Result := OptionsError;
  if Result <> '' then
    Exit;

  ExtractTemporaryFile('KeduPanel.Install.ps1');
  ExtractTemporaryFile('Open-KeduPanel.ps1');
#ifdef KeduEnova
  ExtractTemporaryFile('Biuro.Kedu.dll');
  Script := 'Install-EnovaKedu.ps1';
  Arguments := ' -AddonsDirectory ' + QuotedArgument(Trim(PathsPage.Values[1]));
  if Trim(OptionsPage.Values[0]) <> '' then
    Arguments := Arguments + ' -SchedulerService ' + QuotedArgument(Trim(OptionsPage.Values[0]));
#else
  ExtractTemporaryFile('Biuro-KeduInbox.exe');
  Script := 'Install-PlatnikKedu.ps1';
  Arguments := ' -LocalDirectory ' + QuotedArgument(WizardDirValue);
#endif
  ExtractTemporaryFile(Script);
  Arguments := '-NoLogo -NoProfile -NonInteractive -ExecutionPolicy Bypass -File ' +
    QuotedArgument(ExpandConstant('{tmp}\') + Script) + Arguments +
    ' -Share ' + QuotedArgument(Trim(PathsPage.Values[0]));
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
