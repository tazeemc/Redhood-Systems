# Register (or remove) the Windows scheduled task that publishes RedHood Reads daily.
#
# Run this from the clone the task should run in, after it has .env and redhood.db:
#   .\scripts\install_daily_task.ps1                 # daily at 08:00, last 24 hours
#   .\scripts\install_daily_task.ps1 -At 17:30       # another time
#   .\scripts\install_daily_task.ps1 -Uninstall
#
# The task runs while you are signed in. A run missed because the PC was off or
# asleep starts as soon as it is available again.

param(
    [string]$At       = "08:00",
    [double]$Hours    = 24,
    [string]$TaskName = "RedHood Daily Publish",
    [switch]$Uninstall
)

$ErrorActionPreference = "Stop"

if ($Uninstall) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "Removed '$TaskName'."
    return
}

$RepoDir = Split-Path -Parent $PSScriptRoot
foreach ($needed in ".env", "redhood.db") {
    if (-not (Test-Path (Join-Path $RepoDir $needed))) {
        throw "$needed is missing from $RepoDir - the daily run would fail or publish an empty history."
    }
}

# Marks this clone as safe for daily_publish.ps1 to hard-reset to origin/main.
if (git -C $RepoDir status --porcelain --untracked-files=no) {
    throw "$RepoDir has uncommitted changes. Install from a dedicated clone, not a development checkout."
}
Set-Content -Path (Join-Path $RepoDir ".daily-runtime") -Value "managed by install_daily_task.ps1"

$action = New-ScheduledTaskAction -Execute "powershell.exe" -WorkingDirectory $RepoDir -Argument (
    "-NoProfile -ExecutionPolicy Bypass -WindowStyle Hidden -File `"$RepoDir\scripts\daily_publish.ps1`" -Hours $Hours")
$trigger  = New-ScheduledTaskTrigger -Daily -At $At
$settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -RunOnlyIfNetworkAvailable `
    -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 2)

Register-ScheduledTask -TaskName $TaskName -Action $action -Trigger $trigger -Settings $settings `
    -Description "Runs the RedHood market tape and publishes it to GitHub Pages" -Force | Out-Null

$next = (Get-ScheduledTaskInfo -TaskName $TaskName).NextRunTime
Write-Host "Registered '$TaskName' - next run $next"
Write-Host "Logs: $RepoDir\logs"
