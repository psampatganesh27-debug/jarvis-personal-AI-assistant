# Unregisters the JarvisTray Windows Scheduled Task cleanly.
# No external dependencies required.

Set-StrictMode -Version Latest
$ErrorActionPreference = "Stop"

$TaskName = "JarvisTray"
$Existing = Get-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue

if ($null -eq $Existing) {
    Write-Host "Scheduled Task '$TaskName' is not registered. Nothing to remove."
    exit 0
}

try {
    Stop-ScheduledTask -TaskName $TaskName -ErrorAction SilentlyContinue
} catch {
    # Ignore if the task is not currently running.
}

Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
Write-Host "Unregistered Scheduled Task '$TaskName'."
