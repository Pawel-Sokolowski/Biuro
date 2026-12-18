[CmdletBinding()]
param(
    [Parameter(Mandatory)][string]$Config,
    [switch]$CheckOnly
)

$ErrorActionPreference = 'Stop'
Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing

$settings = Get-Content -LiteralPath $Config -Raw -Encoding UTF8 | ConvertFrom-Json
if ($settings.Mode -notin @('Enova', 'Platnik')) {
    throw 'Nieprawidłowy typ panelu KEDU.'
}
$enova = $settings.Mode -eq 'Enova'
$appName = if ($enova) { 'enova365' } else { 'Płatnik' }
$identity = [Security.Principal.WindowsIdentity]::GetCurrent().Name

function Get-JobAccount {
    if (-not $settings.WindowsTarget) { return 'Sprawdź konto w Usługach Windows.' }
    if ($enova) {
        $service = Get-CimInstance Win32_Service | Where-Object Name -eq $settings.WindowsTarget
        return $service.StartName
    }
    return (Get-ScheduledTask -TaskName $settings.WindowsTarget).Principal.UserId
}

function Open-WindowsAccount {
    if ($enova) {
        Start-Process -FilePath 'mmc.exe' -ArgumentList 'services.msc'
    } else {
        Start-Process -FilePath 'mmc.exe' -ArgumentList 'taskschd.msc'
    }
}

function Open-Operator {
    if ($settings.OperatorProgram) {
        if (-not (Test-Path -LiteralPath $settings.OperatorProgram -PathType Leaf)) {
            throw "Nie znaleziono pliku $appName wskazanego przy instalacji."
        }
        Start-Process -FilePath $settings.OperatorProgram
        return
    }

    $pattern = if ($enova) { '^enova365(?:\s+[\d.]+)?$' } else { '^P[łl]atnik(?:\s+[\d.]+)?$' }
    $shortcuts = @(
        foreach ($folder in 'Programs', 'CommonPrograms') {
            Get-ChildItem -LiteralPath ([Environment]::GetFolderPath($folder)) -Filter '*.lnk' -Recurse -File |
                Where-Object { $_.BaseName -match $pattern }
        }
    )
    if ($shortcuts.Count -eq 1) {
        Start-Process -FilePath $shortcuts[0].FullName
        return
    }

    $picker = [Windows.Forms.OpenFileDialog]::new()
    $picker.Title = "Wybierz program $appName"
    $picker.Filter = 'Program Windows (*.exe)|*.exe'
    $picker.CheckFileExists = $true
    try {
        if ($picker.ShowDialog($form) -eq [Windows.Forms.DialogResult]::OK) {
            Start-Process -FilePath $picker.FileName
        }
    } finally { $picker.Dispose() }
}

function Read-JobLog {
    $filename = if ($enova) { 'eksport.log' } else { 'skrzynka.log' }
    $path = Join-Path $settings.LogDirectory $filename
    if (-not (Test-Path -LiteralPath $path -PathType Leaf)) {
        $path += '.1'
    }
    if (Test-Path -LiteralPath $path -PathType Leaf) {
        $logView.Lines = [string[]]@(Get-Content -LiteralPath $path -Tail 200 -Encoding UTF8)
        $logView.SelectionStart = $logView.TextLength
        $logView.ScrollToCaret()
    } else {
        $logView.Text = 'Brak wpisów. Log pojawi się po uruchomieniu zadania.'
    }
}

function Invoke-PanelAction([scriptblock]$Action) {
    try { & $Action }
    catch {
        [void][Windows.Forms.MessageBox]::Show($form, $_.Exception.Message, $form.Text)
    }
}

$form = [Windows.Forms.Form]::new()
$form.Text = "Biuro KEDU — $appName"
$form.StartPosition = 'CenterScreen'
$form.ClientSize = [Drawing.Size]::new(740, 475)
$form.MinimumSize = [Drawing.Size]::new(650, 400)
$form.AutoScaleMode = 'Dpi'
$form.Font = [Drawing.Font]::new('Segoe UI', 10)
$layout = [Windows.Forms.TableLayoutPanel]::new()
$layout.Dock = 'Fill'
$layout.Padding = [Windows.Forms.Padding]::new(12)
$layout.ColumnCount = 1
$layout.RowCount = 4
[void]$layout.RowStyles.Add([Windows.Forms.RowStyle]::new('AutoSize'))
[void]$layout.RowStyles.Add([Windows.Forms.RowStyle]::new('AutoSize'))
[void]$layout.RowStyles.Add([Windows.Forms.RowStyle]::new('AutoSize'))
[void]$layout.RowStyles.Add([Windows.Forms.RowStyle]::new('Percent', 100))
$form.Controls.Add($layout)

$target = if ($settings.WindowsTarget) { $settings.WindowsTarget } else { 'Usługa Harmonogramu Zadań enova' }
$description = [Windows.Forms.Label]::new()
$description.AutoSize = $true
$description.MaximumSize = [Drawing.Size]::new(680, 0)
$jobAccount = 'Sprawdź konto w ustawieniach Windows.'
if (-not $CheckOnly) {
    try {
        $configuredAccount = Get-JobAccount
        if ($configuredAccount) { $jobAccount = $configuredAccount }
    } catch { }
}
$description.Text = "Zadanie Windows: $target`r`nKonto zadania: $jobAccount`r`nUdział KEDU: $($settings.Share)`r`nKonto otwierające panel: $identity"
$layout.Controls.Add($description, 0, 0)

$buttons = [Windows.Forms.FlowLayoutPanel]::new()
$buttons.AutoSize = $true
$buttons.Dock = 'Fill'
$layout.Controls.Add($buttons, 0, 1)
foreach ($entry in @(
    @{ Caption = 'Konto zadania Windows'; Action = { Open-WindowsAccount } },
    @{ Caption = 'Poświadczenia SMB'; Action = { Start-Process control.exe -ArgumentList '/name Microsoft.CredentialManager' } },
    @{ Caption = "Operator $appName"; Action = { Open-Operator } }
)) {
    $button = [Windows.Forms.Button]::new()
    $button.AutoSize = $true
    $button.Text = $entry.Caption
    $button.Tag = $entry.Action
    $button.Add_Click({ param($sender, $eventArgs) Invoke-PanelAction $sender.Tag })
    $buttons.Controls.Add($button)
}

$logButton = [Windows.Forms.Button]::new()
$logButton.AutoSize = $true
$logButton.Text = 'Odśwież log'
$logButton.Add_Click({ Invoke-PanelAction { Read-JobLog } })
$layout.Controls.Add($logButton, 0, 2)

$logView = [Windows.Forms.TextBox]::new()
$logView.Dock = 'Fill'
$logView.Multiline = $true
$logView.ReadOnly = $true
$logView.ScrollBars = 'Vertical'
$logView.Font = [Drawing.Font]::new('Consolas', 10)
$layout.Controls.Add($logView, 0, 3)

try {
    if ($CheckOnly) {
        Read-JobLog
        return $logView.Text
    }
    $form.Add_Shown({ Invoke-PanelAction { Read-JobLog } })
    [void]$form.ShowDialog()
} finally { $form.Dispose() }
