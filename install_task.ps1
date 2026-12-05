# Registers a Windows Scheduled Task that runs update.py (scrape -> build -> commit -> push) every 4 hours.
# The leaderboards recalculate around 06:00 UTC; the first run of the day is 30 minutes after that in
# US Eastern time, and the other five give a failed region several more chances before its ranking is
# replaced. Runs that find nothing new commit nothing. Missed runs (PC off/asleep) run on wake.
#
#   powershell -ExecutionPolicy Bypass -File install_task.ps1            # install / update
#   powershell -ExecutionPolicy Bypass -File install_task.ps1 -Remove    # uninstall
param([switch]$Remove)

$TaskName = "Historical Crucible Rankings"

if ($Remove) {
    Unregister-ScheduledTask -TaskName $TaskName -Confirm:$false
    Write-Host "Removed scheduled task '$TaskName'."
    return
}

$Script = Join-Path $PSScriptRoot "update.py"
$Python = (Get-Command python -ErrorAction Stop).Source
$PythonW = Join-Path (Split-Path $Python) "pythonw.exe"
if (-not (Test-Path $PythonW)) { $PythonW = $Python }

$Action = New-ScheduledTaskAction -Execute $PythonW -Argument "`"$Script`"" -WorkingDirectory $PSScriptRoot
$Triggers = foreach ($t in "1:30 AM", "5:30 AM", "9:30 AM", "1:30 PM", "5:30 PM", "9:30 PM") {
    New-ScheduledTaskTrigger -Daily -At $t
}
$Settings = New-ScheduledTaskSettingsSet -StartWhenAvailable -AllowStartIfOnBatteries `
    -DontStopIfGoingOnBatteries -RunOnlyIfNetworkAvailable -MultipleInstances IgnoreNew `
    -ExecutionTimeLimit (New-TimeSpan -Hours 3)

Register-ScheduledTask -TaskName $TaskName -Action $Action -Trigger $Triggers -Settings $Settings `
    -Description "Scrapes the FFXIV Crucible leaderboards, rebuilds docs/ and pushes it to GitHub Pages." -Force | Out-Null

Write-Host "Registered '$TaskName' -> $PythonW `"$Script`""
Write-Host "Logs: $(Join-Path $PSScriptRoot 'data\scrape.log')"
