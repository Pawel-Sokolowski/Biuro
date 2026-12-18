#Requires -RunAsAdministrator
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$AddonsDirectory,
    [Parameter(Mandatory = $true)][string]$Share,
    [string]$SchedulerService = '',
    [string]$OperatorProgram = ''
)

$ErrorActionPreference = 'Stop'
if (-not [IO.Path]::IsPathRooted($Share)) {
    throw 'Podaj pełną ścieżkę udziału KEDU, najlepiej UNC.'
}
if (-not (Test-Path -LiteralPath $AddonsDirectory -PathType Container)) {
    throw 'Wskaż istniejący katalog dodatków używany przez enova i Harmonogram Zadań.'
}
$addon = Join-Path $PSScriptRoot 'Biuro.Kedu.dll'
if (-not (Test-Path -LiteralPath $addon -PathType Leaf)) {
    $addon = Join-Path $PSScriptRoot '..\..\addons\enova\bin\Release\Biuro.Kedu.dll'
}
if (-not (Test-Path -LiteralPath $addon -PathType Leaf)) {
    throw 'Skrypt instalacyjny wymaga pliku Biuro.Kedu.dll z tej samej paczki.'
}
. (Join-Path $PSScriptRoot 'KeduPanel.Install.ps1')
$panelDirectory = Join-Path $env:ProgramData 'Biuro\Kedu\Enova'
$logDirectory = Join-Path $panelDirectory 'logi'
$service = $null
if ($SchedulerService) {
    $service = Get-CimInstance Win32_Service | Where-Object Name -eq $SchedulerService
    if (-not $service) { throw 'Nie znaleziono wskazanej usługi Harmonogramu Zadań.' }
} else {
    $candidates = @(Get-CimInstance Win32_Service | Where-Object PathName -match '(?i)\bSonetaServer\.(exe|dll)\b')
    if ($candidates.Count -eq 1) { $service = $candidates[0] }
}

Install-KeduPanel -Mode Enova -Directory $panelDirectory -LogDirectory $logDirectory `
    -Share $Share -OperatorProgram $OperatorProgram -WindowsTarget $service.Name
if ($service -and $service.StartName -ne 'LocalSystem') {
    $account = $service.StartName
    if ($account.StartsWith('.\')) { $account = "$env:COMPUTERNAME\$($account.Substring(2))" }
    $acl = Get-Acl -LiteralPath $logDirectory
    $rule = [Security.AccessControl.FileSystemAccessRule]::new(
        $account, 'Modify', 'ContainerInherit, ObjectInherit', 'None', 'Allow')
    $acl.SetAccessRule($rule)
    Set-Acl -LiteralPath $logDirectory -AclObject $acl
} elseif (-not $service) {
    Write-Warning 'Jeżeli HZ działa pod osobnym kontem, użyj -SchedulerService, aby przyznać temu kontu zapis logów.'
}
[Environment]::SetEnvironmentVariable('BIURO_KEDU_ENOVA_LOG', (Join-Path $logDirectory 'eksport.log'), 'Machine')
$destination = Join-Path $AddonsDirectory 'Biuro.Kedu.dll'
Copy-Item -LiteralPath $addon -Destination $destination -Force
[Environment]::SetEnvironmentVariable('BIURO_KEDU_SHARE', $Share, 'Machine')
Write-Host 'Zainstalowano dodatek eksportu KEDU. Po restarcie usług zainstaluj harmonogram w wybranych bazach enova.'
