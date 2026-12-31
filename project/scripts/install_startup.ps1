# Registers the JarvisTray Windows Scheduled Task for the current user at logon.
# No external dependencies required.

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$TaskName = "JarvisTray"
$ScriptDir = Split-Path -Parent $MyInvocation.MyCommand.Path
$ProjectDir = (Resolve-Path (Join-Path $ScriptDir "..")).Path
$WorkspaceDir = Split-Path -Parent $ProjectDir
$PythonwPath = Join-Path $WorkspaceDir ".venv\Scripts\pythonw.exe"
$TrayScript = Join-Path $ProjectDir "tray.py"

if (-not (Test-Path -LiteralPath $PythonwPath)) {
    throw "pythonw.exe not found at '$PythonwPath'. Create/verify the .venv before registering startup."
}
if (-not (Test-Path -LiteralPath $TrayScript)) {
    throw "tray.py not found at '$TrayScript'."
}

$CurrentUser = [System.Security.Principal.WindowsIdentity]::GetCurrent().Name

$Action = New-ScheduledTaskAction `
    -Execute $PythonwPath `
    -Argument ('"' + $TrayScript + '"') `
    -WorkingDirectory $ProjectDir

$Trigger = New-ScheduledTaskTrigger -AtLogOn -User $CurrentUser
$Trigger.Delay = "PT10S"

$Principal = New-ScheduledTaskPrincipal `
    -UserId $CurrentUser `
    -LogonType Interactive `
    -RunLevel Limited

# Explicitly allow running on battery power (DisallowStartIfOnBatteries = False).
$Settings = New-ScheduledTaskSettingsSet `
    -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries `
    -StartWhenAvailable `
    -ExecutionTimeLimit ([TimeSpan]::Zero) `
    -MultipleInstances IgnoreNew

Register-ScheduledTask `
    -TaskName $TaskName `
    -Action $Action `
    -Trigger $Trigger `
    -Principal $Principal `
    -Settings $Settings `
    -Description "Starts Jarvis Windows system-tray controller at user logon (windowless via pythonw.exe)." `
    -Force | Out-Null

$Registered = Get-ScheduledTask -TaskName $TaskName
Write-Host "Registered Scheduled Task: $($Registered.TaskName)"
Write-Host "  User:                         $CurrentUser"
Write-Host "  Execute:                      $PythonwPath"
Write-Host "  Argument:                     `"$TrayScript`""
Write-Host "  WorkingDirectory:             $ProjectDir"
Write-Host "  Logon Delay:                  $($Registered.Triggers[0].Delay)"
Write-Host "  DisallowStartIfOnBatteries:   $($Registered.Settings.DisallowStartIfOnBatteries)"
