# Runs Jarvis tray controller under a minimal watchdog that restarts after 2s
# on unexpected exit and stops cleanly only when manual exit is triggered.

param(
    [switch]$Console
)

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ProjectDir = (Resolve-Path (Join-Path $ScriptDir "..")).Path
$WorkspaceDir = Split-Path -Parent $ProjectDir
$ExeName = if ($Console) { "python.exe" } else { "pythonw.exe" }
$PythonPath = Join-Path $WorkspaceDir ".venv\Scripts\$ExeName"
$TrayScript = Join-Path $ProjectDir "tray.py"
$LogsDir = Join-Path $ProjectDir "logs"
$WatchdogLog = Join-Path $LogsDir "watchdog.log"
$ManualExitSentinel = Join-Path $LogsDir ".manual_exit"

if (-not (Test-Path -LiteralPath $PythonPath)) {
    throw "$ExeName not found at '$PythonPath'."
}
if (-not (Test-Path -LiteralPath $TrayScript)) {
    throw "tray.py not found at '$TrayScript'."
}

New-Item -ItemType Directory -Path $LogsDir -Force | Out-Null
Remove-Item -LiteralPath $ManualExitSentinel -Force -ErrorAction SilentlyContinue

function Write-WatchdogLog([string]$Message) {
    $ts = (Get-Date).ToString("o")
    Add-Content -LiteralPath $WatchdogLog -Value "$ts | $Message" -Encoding UTF8
}

$env:JARVIS_WATCHDOG = "1"
Write-WatchdogLog "watchdog_start exe=$PythonPath"

try {
    while ($true) {
        $proc = Start-Process `
            -FilePath $PythonPath `
            -ArgumentList ('"' + $TrayScript + '"') `
            -WorkingDirectory $ProjectDir `
            -PassThru `
            -Wait
        $code = $proc.ExitCode

        if (Test-Path -LiteralPath $ManualExitSentinel) {
            Remove-Item -LiteralPath $ManualExitSentinel -Force -ErrorAction SilentlyContinue
            Write-WatchdogLog "manual_exit detected (pid=$($proc.Id) exit_code=$code); stopping watchdog"
            break
        }

        Write-WatchdogLog "unexpected_exit (pid=$($proc.Id) exit_code=$code); restarting in 2s"
        Start-Sleep -Seconds 2
    }
}
finally {
    Write-WatchdogLog "watchdog_stop"
}
