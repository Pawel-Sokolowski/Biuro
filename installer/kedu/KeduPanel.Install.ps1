function Install-KeduPanel {
    param(
        [ValidateSet('Enova', 'Platnik')][string]$Mode,
        [string]$Directory,
        [string]$LogDirectory,
        [string]$Share,
        [string]$OperatorProgram,
        [string]$WindowsTarget
    )

    [void](New-Item -ItemType Directory -Force -Path $Directory, $LogDirectory)
    $panel = Join-Path $Directory 'Open-KeduPanel.ps1'
    $config = Join-Path $Directory 'panel.json'
    Copy-Item -LiteralPath (Join-Path $PSScriptRoot 'Open-KeduPanel.ps1') -Destination $panel -Force
    @{
        Mode = $Mode
        LogDirectory = $LogDirectory
        Share = $Share
        OperatorProgram = $OperatorProgram
        WindowsTarget = $WindowsTarget
    } | ConvertTo-Json | Set-Content -LiteralPath $config -Encoding UTF8

    $label = if ($Mode -eq 'Enova') { 'Biuro KEDU - Enova' } else { 'Biuro KEDU - Platnik' }
    $folder = if ($Mode -eq 'Enova') { 'CommonPrograms' } else { 'Programs' }
    $shortcutPath = Join-Path ([Environment]::GetFolderPath($folder)) "$label.lnk"
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($shortcutPath)
    $shortcut.TargetPath = Join-Path $PSHOME 'powershell.exe'
    if (-not (Test-Path -LiteralPath $shortcut.TargetPath -PathType Leaf)) {
        $shortcut.TargetPath = Join-Path $env:SystemRoot 'System32\WindowsPowerShell\v1.0\powershell.exe'
    }
    $shortcut.Arguments = '-NoProfile -STA -WindowStyle Hidden -ExecutionPolicy Bypass -File "{0}" -Config "{1}"' -f $panel, $config
    $shortcut.WorkingDirectory = $Directory
    $shortcut.Save()
}
