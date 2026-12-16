#Requires -RunAsAdministrator
[CmdletBinding()]
param(
    [Parameter(Mandatory = $true)][string]$AddonsDirectory,
    [Parameter(Mandatory = $true)][string]$Share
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
$destination = Join-Path $AddonsDirectory 'Biuro.Kedu.dll'
Copy-Item -LiteralPath $addon -Destination $destination -Force
[Environment]::SetEnvironmentVariable('BIURO_KEDU_SHARE', $Share, 'Machine')
Write-Host 'Zainstalowano dodatek eksportu KEDU. Po restarcie usług zainstaluj harmonogram w wybranych bazach enova.'
