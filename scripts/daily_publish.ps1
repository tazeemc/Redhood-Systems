# RedHood Systems - unattended daily publish (run by Windows Task Scheduler).
#
# Runs in a dedicated "runtime" clone that owns its own redhood.db and .env:
#   1. syncs the code to origin/main (only when the .daily-runtime marker exists,
#      so it can never reset a development checkout),
#   2. runs run.ps1 for the last -Hours hours, which publishes to GitHub Pages,
#   3. exits non-zero unless the log confirms the report was published.
#
# Install with scripts\install_daily_task.ps1. Logs: logs\daily_<timestamp>.log

param(
    [double]$Hours = 24
)

$RepoDir = Split-Path -Parent $PSScriptRoot
$LogDir  = Join-Path $RepoDir "logs"
New-Item -ItemType Directory -Force $LogDir | Out-Null
$Log = Join-Path $LogDir ("daily_{0}.log" -f (Get-Date -Format "yyyyMMdd_HHmmss"))

function Write-Log([string]$msg) {
    "$(Get-Date -Format 's')  $msg" | Out-File -FilePath $Log -Append -Encoding utf8
}

Set-Location $RepoDir

if (Test-Path (Join-Path $RepoDir ".daily-runtime")) {
    git fetch --quiet origin main 2>$null
    if ($LASTEXITCODE -eq 0) {
        git reset --quiet --hard origin/main 2>$null
        Write-Log "Code synced to $(git rev-parse --short HEAD)"
    } else {
        Write-Log "WARNING: git fetch failed; running the code already on disk"
    }
}

$env:PYTHONIOENCODING = "utf-8"
Write-Log "Running run.ps1 -Hours $Hours"
# cmd does the redirection so PowerShell 5.1 neither re-encodes the output nor
# turns stderr lines into errors.
cmd /c "powershell -NoProfile -ExecutionPolicy Bypass -File `"$RepoDir\run.ps1`" -Hours $Hours >> `"$Log`" 2>&1"
$runExit = $LASTEXITCODE

# The aggregator reports publish failures as warnings and still exits 0, so the
# log is the only reliable signal.
$published = Select-String -Path $Log -SimpleMatch "[GitHub Pages] Published:" -Quiet

# Keep a month of logs.
Get-ChildItem $LogDir -Filter "daily_*.log" |
    Where-Object { $_.LastWriteTime -lt (Get-Date).AddDays(-30) } |
    Remove-Item -Force

if ($published) {
    Write-Log "OK: report published (run.ps1 exit $runExit)"
    exit 0
}
Write-Log "FAILED: no publish confirmation (run.ps1 exit $runExit)"
exit 1
