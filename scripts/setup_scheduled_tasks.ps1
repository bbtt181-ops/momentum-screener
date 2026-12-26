<#
.SYNOPSIS
  Repairs/creates the three Momentum Screener Windows Scheduled Tasks to
  all run through the DST-safe wrapper (run_task.ps1), backing up every
  existing task definition first.

.DESCRIPTION
  Fixes found by live audit on 2026-09-05:
    - MomentumScreenerDailyScan:  no WorkingDirectory set; fixed local-time
      trigger (22:00 Israel time) not DST-safe relative to NY close.
    - MomentumScreenerWatchdog:   STILL POINTS TO THE DELETED "watchdog.py"
      (renamed to scan_watchdog.py on 2026-09-01) -- this task has been
      silently failing at launch (LastTaskResult=2, Python's own
      "file not found" exit code) since the rename, which is also why
      watchdog.log has not had a new line since 2026-08-26.
    - No Watchlist Monitor task exists at all yet (confirmed by
      docs/WATCHLIST_MONITOR.md: "Not yet registered as a Scheduled Task
      by this delivery").

  This script repairs the two existing tasks IN PLACE (same task names,
  same triggers-fire-every-10-min design as the new Monitor task -- see
  run_task.ps1's own docstring for why) and creates the missing Monitor
  task, after exporting every existing task's current XML definition to
  a timestamped backup folder.

  Run this ONCE, from an elevated or normal PowerShell (elevation is not
  required -- these are per-user tasks, same as the existing ones).
#>

$ErrorActionPreference = "Stop"
$RepoRoot = "C:\Users\PC\Desktop\momentum-screener"
$Stamp = Get-Date -Format "yyyyMMddTHHmmssZ"
$BackupDir = Join-Path $RepoRoot "backups\scheduled_tasks_$Stamp"
New-Item -ItemType Directory -Force -Path $BackupDir | Out-Null

$TaskNames = @("MomentumScreenerDailyScan", "MomentumScreenerWatchdog", "MomentumScreenerWatchlistMonitor")

Write-Output "=== Backing up existing task definitions to $BackupDir ==="
foreach ($tn in $TaskNames) {
    $existing = Get-ScheduledTask -TaskName $tn -ErrorAction SilentlyContinue
    if ($existing) {
        $xmlPath = Join-Path $BackupDir "$tn.xml"
        schtasks /query /tn $tn /xml ONE | Out-File -FilePath $xmlPath -Encoding unicode
        Write-Output "Backed up: $tn -> $xmlPath"
    } else {
        Write-Output "$tn does not exist yet -- will be created (no backup needed)."
    }
}

$WrapperPath = Join-Path $RepoRoot "scripts\run_task.ps1"
if (-not (Test-Path $WrapperPath)) {
    throw "Wrapper script not found at $WrapperPath -- aborting before touching any scheduled task."
}

function New-WrapperAction([string]$Role) {
    $arg = "-NoProfile -ExecutionPolicy Bypass -File `"$WrapperPath`" -Role $Role"
    return New-ScheduledTaskAction -Execute "powershell.exe" -Argument $arg -WorkingDirectory $RepoRoot
}

# Fires every 10 minutes, indefinitely (10-year duration is the standard
# practical stand-in for "forever" -- New-ScheduledTaskTrigger has no true
# infinite-duration parameter). run_task.ps1 itself decides, every tick,
# whether this particular role should actually do anything right now.
$Trigger = New-ScheduledTaskTrigger -Once -At (Get-Date) `
    -RepetitionInterval (New-TimeSpan -Minutes 10) `
    -RepetitionDuration (New-TimeSpan -Days 3650)

# IgnoreNew = a still-running instance of a task blocks a new tick from
# starting a second overlapping instance of that SAME task (requirement:
# prevent overlapping instances). This matches the existing tasks' own
# prior settings (see the backups/scheduled_tasks_20260901/*.xml exports).
$Settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable

Write-Output "`n=== Registering/repairing tasks (same names preserved) ==="
Register-ScheduledTask -TaskName "MomentumScreenerDailyScan" `
    -Action (New-WrapperAction "dailyscan") -Trigger $Trigger -Settings $Settings -Force | Out-Null
Write-Output "MomentumScreenerDailyScan: repaired (working directory set, now via DST-safe wrapper)."

Register-ScheduledTask -TaskName "MomentumScreenerWatchdog" `
    -Action (New-WrapperAction "watchdog") -Trigger $Trigger -Settings $Settings -Force | Out-Null
Write-Output "MomentumScreenerWatchdog: repaired (now launches scan_watchdog.py via the wrapper, not the deleted watchdog.py)."

Register-ScheduledTask -TaskName "MomentumScreenerWatchlistMonitor" `
    -Action (New-WrapperAction "monitor") -Trigger $Trigger -Settings $Settings -Force | Out-Null
Write-Output "MomentumScreenerWatchlistMonitor: created (every 10 minutes; self-gates to real market hours internally)."

Write-Output "`n=== Verifying ==="
Get-ScheduledTask | Where-Object { $_.TaskName -match 'Momentum' } | ForEach-Object {
    $info = Get-ScheduledTaskInfo -TaskName $_.TaskName
    [PSCustomObject]@{
        TaskName       = $_.TaskName
        State          = $_.State
        Action         = ($_.Actions | ForEach-Object { "$($_.Execute) $($_.Arguments)" }) -join ' | '
        WorkingDir     = ($_.Actions | ForEach-Object { $_.WorkingDirectory }) -join ' | '
        NextRunTime    = $info.NextRunTime
        LastTaskResult = $info.LastTaskResult
    }
} | Format-List
