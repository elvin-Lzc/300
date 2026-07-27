param(
    [Parameter(Mandatory = $true)]
    [ValidateSet('Install', 'Start', 'Stop', 'Status', 'Uninstall')]
    [string]$Action
)

$ErrorActionPreference = 'Stop'
$skillRoot = [System.IO.Path]::GetFullPath((Join-Path $PSScriptRoot '..'))
$entryPath = Join-Path $PSScriptRoot 'ih_monitor_entry.py'
$projectRoot = 'C:\Users\liang\Documents\Codex\2026-07-01\ru\铜铝监控'
$pythonPath = 'C:\Users\liang\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\python.exe'
$pythonwPath = 'C:\Users\liang\.cache\codex-runtimes\codex-primary-runtime\dependencies\python\pythonw.exe'
$startupDirectory = [Environment]::GetFolderPath('Startup')
$shortcutPath = Join-Path $startupDirectory 'IH Basis Realtime Monitor.lnk'
$residentArguments = ('-B "{0}" realtime-monitor --resident' -f $entryPath)

function Get-IHStatus {
    $json = & $pythonPath -B $entryPath realtime-monitor --status 2>&1
    if ($LASTEXITCODE -ne 0) {
        throw ($json -join [Environment]::NewLine)
    }
    $status = ($json -join [Environment]::NewLine) | ConvertFrom-Json
    [pscustomobject]@{
        ProcessRunning = [bool]$status.process_running
        RuntimeSource = $status.runtime_source
        ProcessStatus = $status.process_status
        Phase = $status.phase
        HeartbeatAt = $status.heartbeat_at
        LastQuoteAt = $status.last_processed_quote_at
        LastError = $status.last_error
        ThresholdSource = $status.threshold_source
        ThresholdVersion = $status.threshold_version
        ThresholdObservations = $status.threshold_observations
        ThresholdFallbackReason = $status.threshold_fallback_reason
        Symbol = $status.symbol
        Slot = $status.slot
        SelectionMethod = $status.selection_method
        SelectionReason = $status.selection_reason
        BasisPercent = $status.basis_percent
        AnnualizedBasisPercent = $status.annualized_basis_percent
        NetAnnualizedBasisPercent = $status.net_annualized_basis_percent
        AlertLevel = $status.alert_level
        Extreme = $status.extreme
        NotifiedLevels = @($status.notified_levels) -join ','
        EmailStatus = $status.email_status
        LoginStartupInstalled = Test-Path -LiteralPath $shortcutPath
        LoginShortcut = $shortcutPath
    }
}

function Start-IHMonitor {
    $status = Get-IHStatus
    if ($status.ProcessRunning) {
        return $status
    }
    if (-not (Test-Path -LiteralPath $pythonwPath)) {
        throw "Python windowless runtime not found: $pythonwPath"
    }
    $processPath = [Environment]::GetEnvironmentVariable('Path', 'Process')
    [Environment]::SetEnvironmentVariable('PATH', $null, 'Process')
    [Environment]::SetEnvironmentVariable('Path', $processPath, 'Process')
    Start-Process -FilePath $pythonwPath -ArgumentList $residentArguments -WorkingDirectory $PSScriptRoot -WindowStyle Hidden | Out-Null
    Start-Sleep -Seconds 2
    return Get-IHStatus
}

function Stop-IHMonitor {
    $status = Get-IHStatus
    if (-not $status.ProcessRunning) {
        return $status
    }
    $null = & $pythonPath -B $entryPath realtime-monitor --stop 2>&1
    for ($attempt = 0; $attempt -lt 70; $attempt++) {
        Start-Sleep -Seconds 1
        $status = Get-IHStatus
        if (-not $status.ProcessRunning) {
            return $status
        }
    }
    throw 'IH resident monitor did not stop within 70 seconds.'
}

function Install-LoginShortcut {
    if (-not (Test-Path -LiteralPath $startupDirectory)) {
        New-Item -ItemType Directory -Path $startupDirectory -Force | Out-Null
    }
    $shell = New-Object -ComObject WScript.Shell
    $shortcut = $shell.CreateShortcut($shortcutPath)
    $shortcut.TargetPath = $pythonwPath
    $shortcut.Arguments = $residentArguments
    $shortcut.WorkingDirectory = $PSScriptRoot
    $shortcut.WindowStyle = 7
    $shortcut.Description = 'Self-contained IH basis realtime monitor skill'
    $shortcut.Save()
}

switch ($Action) {
    'Install' {
        Install-LoginShortcut
        Start-IHMonitor
    }
    'Start' {
        Start-IHMonitor
    }
    'Stop' {
        Stop-IHMonitor
    }
    'Status' {
        Get-IHStatus
    }
    'Uninstall' {
        Stop-IHMonitor | Out-Null
        if (Test-Path -LiteralPath $shortcutPath) {
            Remove-Item -LiteralPath $shortcutPath -Force
        }
        Get-IHStatus
    }
}
