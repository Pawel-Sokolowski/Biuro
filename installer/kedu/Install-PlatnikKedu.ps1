[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$Share,
    [string]$LocalDirectory = (Join-Path $env:LOCALAPPDATA 'BiuroKeduPlatnik'),
    [ValidateSet('5.6', '5.7')][string]$Schema = '5.7',
    [ValidateRange(1, 120)][int]$IntervalMinutes = 5,
    [string]$OperatorProgram = ''
)

$ErrorActionPreference = 'Stop'
foreach ($directory in @($Share, $LocalDirectory)) {
    if (-not [IO.Path]::IsPathRooted($directory) -or $directory -match '["\r\n]') {
        throw 'Użyj pełnych ścieżek do udziału KEDU i lokalnej skrzynki.'
    }
}
$receiver = Join-Path $PSScriptRoot 'Biuro-KeduInbox.exe'
if (-not (Test-Path -LiteralPath $receiver -PathType Leaf)) {
    $receiver = Join-Path $PSScriptRoot '..\..\dist\Biuro-KeduInbox.exe'
}
if (-not (Test-Path -LiteralPath $receiver -PathType Leaf)) {
    throw 'Skrypt instalacyjny wymaga Biuro-KeduInbox.exe z tej samej paczki.'
}
$install = Join-Path $LocalDirectory 'program'
$inbox = Join-Path $LocalDirectory 'skrzynka'
[void](New-Item -ItemType Directory -Force -Path $install, $inbox)
$executable = Join-Path $install 'Biuro-KeduInbox.exe'
Copy-Item -LiteralPath $receiver -Destination $executable -Force
$shareArgument = $Share.TrimEnd('\')
if ($shareArgument -match '^[A-Za-z]:$') { $shareArgument += '\.' }
$arguments = '--share "{0}" --local "{1}" --schema {2}' -f $shareArgument, $inbox.TrimEnd('\'), $Schema
$action = New-ScheduledTaskAction -Execute $executable -Argument $arguments -WorkingDirectory $install
$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date).AddMinutes(1) `
    -RepetitionInterval (New-TimeSpan -Minutes $IntervalMinutes)
$identity = [Security.Principal.WindowsIdentity]::GetCurrent().Name
$principal = New-ScheduledTaskPrincipal -UserId $identity -LogonType Interactive -RunLevel Limited
$taskName = 'Biuro - skrzynka KEDU Platnik'
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Minutes 15)
Register-ScheduledTask -TaskName $taskName -Action $action -Trigger $trigger `
    -Principal $principal -Settings $settings -Description 'Cykliczny odczyt i weryfikacja plików KEDU' -Force | Out-Null
. (Join-Path $PSScriptRoot 'KeduPanel.Install.ps1')
Install-KeduPanel -Mode Platnik -Directory $install -LogDirectory (Join-Path $inbox 'logi') `
    -Share $Share -OperatorProgram $OperatorProgram -WindowsTarget $taskName
Write-Host "Zainstalowano cykliczny odczyt KEDU. Stan i pliki będą w katalogu $inbox."
