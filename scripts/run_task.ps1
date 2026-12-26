<#
.SYNOPSIS
  DST-safe wrapper for the three Momentum Screener scheduled tasks.

.DESCRIPTION
  Windows Scheduled Task triggers are anchored to this machine's LOCAL
  timezone (Asia/Jerusalem) and do not know about America/New_York DST
  transitions, which do not happen on the same calendar dates as Israel's.
  A hard-coded local trigger time (e.g. "22:00 daily") silently drifts by
  up to 1 hour relative to the real US market close during the ~2-4 week
  windows each spring/fall when the two DST shifts are not aligned.

  The fix used here: the underlying Windows trigger just fires this
  wrapper every 10 minutes, all day, every day (see setup_scheduled_tasks.ps1).
  ALL "should this actually do something right now" logic lives here, in
  code that computes the real America/New_York time via .NET's
  TimeZoneInfo (which correctly encodes US DST rules), never Windows'
  local clock.

  Every invocation (start / skip / finish / exit code) is appended to
  scheduler_wrapper.log next to this script's repo root, in addition to
  each Python script's own log (daily_scan.log / watchdog.log /
  .watchlist_state/monitor_run.log), so a run can always be reconstructed
  after the fact from Task Scheduler's own "Last Run Result" plus this log.

.PARAMETER Role
  Which of the three scheduled jobs this invocation represents.
#>
param(
    [Parameter(Mandatory=$true)]
    [ValidateSet("dailyscan","watchdog","monitor")]
    [string]$Role,

    # Validation-only escape hatch (per the execution prompt's own allowance:
    # "A wrapper test/force mode may bypass only its time window for
    # validation. It must not bypass Dry Run or fabricate application
    # success."). This bypasses ONLY the NY-time window and the
    # already-ran-today marker check below -- it does NOT touch
    # WATCHLIST_MONITOR_DRY_RUN, does NOT fabricate a success result, and
    # the underlying python script's real exit code is still what gets
    # logged and returned.
    [switch]$Force,

    # Explicit scheduler-plumbing self-test. Normal registered tasks never
    # set this. It lets deployment validation prove that a non-zero wrapper
    # result reaches Task Scheduler without running or falsifying app logic.
    [int]$ValidationExitCode = -1,

    # Deployment-only proof that a native Python child failure is
    # propagated unchanged through this wrapper to Task Scheduler.
    [switch]$ValidationChildFailure
)

$ErrorActionPreference = "Stop"
$RepoRoot = "C:\Users\PC\Desktop\momentum-screener"
Set-Location $RepoRoot

$LogPath = Join-Path $RepoRoot "scheduler_wrapper.log"
$StateDir = Join-Path $RepoRoot ".schedule_state"
New-Item -ItemType Directory -Force -Path $StateDir | Out-Null

function Write-Log([string]$msg) {
    $line = "[{0}] [{1}] {2}" -f (Get-Date -Format "yyyy-MM-dd HH:mm:ss"), $Role, $msg
    Add-Content -Path $LogPath -Value $line
}

# Real America/New_York time, DST-correct, independent of this machine's
# own local timezone -- this is the only clock this script trusts.
$NyTz    = [System.TimeZoneInfo]::FindSystemTimeZoneById("Eastern Standard Time")
$NowUtc  = [System.DateTime]::UtcNow
$NowNy   = [System.TimeZoneInfo]::ConvertTimeFromUtc($NowUtc, $NyTz)
$TodayNy = $NowNy.ToString("yyyy-MM-dd")

Write-Log ("START -- NY time now = {0}" -f $NowNy.ToString("yyyy-MM-dd HH:mm:ss"))

if ($ValidationExitCode -ge 0) {
    Write-Log ("VALIDATION -- returning requested exit code {0}" -f $ValidationExitCode)
    exit $ValidationExitCode
}

$PythonExe = Join-Path $RepoRoot ".venv\Scripts\python.exe"

function Invoke-PythonScript {
    param([string[]]$PyArgs)
    Write-Log ("RUN -- `"$PythonExe`" " + ($PyArgs -join ' '))
    # Keep child output visible without leaking it into this function's
    # success stream; callers must receive one value only: the exit code.
    # Windows PowerShell treats redirected native stderr as error records.
    # Preserve diagnostics without aborting on nonfatal Python warnings.
    $savedErrorActionPreference = $ErrorActionPreference
    try {
        $ErrorActionPreference = "Continue"
        & $PythonExe @PyArgs 2>&1 | Out-Host
        $code = $LASTEXITCODE
    } finally {
        $ErrorActionPreference = $savedErrorActionPreference
    }
    Write-Log ("FINISH -- exit code = {0}" -f $code)
    return $code
}

if ($ValidationChildFailure) {
    Write-Log "VALIDATION -- launching Python child that intentionally exits 23"
    $code = Invoke-PythonScript -PyArgs @("-c", "import sys; sys.exit(23)")
    Write-Log ("END -- validation child exit code = {0}" -f $code)
    exit $code
}

switch ($Role) {
    "monitor" {
        # watchlist_monitor.run_monitor already self-gates on the real NY
        # market session internally (auto-detects intraday / eod /
        # sync_only) -- it is cheap and safe to invoke every tick,
        # including outside market hours, and it has its own file lock
        # (watchlist_monitor/lock.py) against overlap on top of this
        # task's own IgnoreNew policy.
        $code = Invoke-PythonScript -PyArgs @("-m", "watchlist_monitor.run_monitor")
    }
    "dailyscan" {
        $markerPath = Join-Path $StateDir "last_dailyscan_run_date.txt"
        $already = (Test-Path $markerPath) -and ((Get-Content $markerPath -ErrorAction SilentlyContinue) -eq $TodayNy)
        $isTradingWeekday = $NowNy.DayOfWeek -notin @(
            [System.DayOfWeek]::Saturday, [System.DayOfWeek]::Sunday
        )
        # Start early enough for the historically 12-17 minute scan to
        # finish before the Monitor's 15:45-16:00 NY EOD window.
        $windowStart = $NowNy.Date.AddHours(15).AddMinutes(25)
        $windowEnd   = $NowNy.Date.AddHours(15).AddMinutes(35)
        if ($Force) {
            Write-Log "FORCE -- bypassing time-window/already-ran check for validation (Force switch set)"
            $code = Invoke-PythonScript -PyArgs @("daily_scan.py")
            Write-Log ("(FORCE run -- NOT marked as today's official run; marker file left untouched) exit code $code")
        } elseif (-not $isTradingWeekday) {
            Write-Log "SKIP -- NY date $TodayNy is not a trading weekday"
            $code = 0
        } elseif ($already) {
            Write-Log "SKIP -- already ran for NY trading date $TodayNy"
            $code = 0
        } elseif ($NowNy -lt $windowStart -or $NowNy -gt $windowEnd) {
            Write-Log ("SKIP -- outside daily-scan window ({0}-{1} NY); current NY time {2}" -f `
                $windowStart.ToString("HH:mm"), $windowEnd.ToString("HH:mm"), $NowNy.ToString("HH:mm"))
            $code = 0
        } else {
            $code = Invoke-PythonScript -PyArgs @("daily_scan.py")
            if ($code -eq 0) {
                Set-Content -Path $markerPath -Value $TodayNy
                Write-Log "Marked daily scan as successful for $TodayNy"
            } else {
                Write-Log ("FAILED -- daily scan exit code $code; marker was not written so a later tick can retry")
            }
        }
    }
    "watchdog" {
        $markerPath = Join-Path $StateDir "last_watchdog_run_date.txt"
        $already = (Test-Path $markerPath) -and ((Get-Content $markerPath -ErrorAction SilentlyContinue) -eq $TodayNy)
        $isTradingWeekday = $NowNy.DayOfWeek -notin @(
            [System.DayOfWeek]::Saturday, [System.DayOfWeek]::Sunday
        )
        $windowStart = $NowNy.Date.AddHours(15).AddMinutes(50)
        $windowEnd   = $NowNy.Date.AddHours(16).AddMinutes(15)
        if ($Force) {
            Write-Log "FORCE -- bypassing time-window/already-ran check for validation (Force switch set)"
            $code = Invoke-PythonScript -PyArgs @("scan_watchdog.py")
            Write-Log ("(FORCE run -- NOT marked as today's official run; marker file left untouched) exit code $code")
        } elseif (-not $isTradingWeekday) {
            Write-Log "SKIP -- NY date $TodayNy is not a trading weekday"
            $code = 0
        } elseif ($already) {
            Write-Log "SKIP -- already ran for NY trading date $TodayNy"
            $code = 0
        } elseif ($NowNy -lt $windowStart -or $NowNy -gt $windowEnd) {
            Write-Log ("SKIP -- outside watchdog window ({0}-{1} NY); current NY time {2}" -f `
                $windowStart.ToString("HH:mm"), $windowEnd.ToString("HH:mm"), $NowNy.ToString("HH:mm"))
            $code = 0
        } else {
            $code = Invoke-PythonScript -PyArgs @("scan_watchdog.py")
            if ($code -eq 0) {
                Set-Content -Path $markerPath -Value $TodayNy
                Write-Log "Marked watchdog as successful for $TodayNy"
            } else {
                Write-Log ("FAILED -- watchdog exit code $code; marker was not written so a later tick can retry")
            }
        }
    }
}

if ($null -eq $code) { $code = 0 }
Write-Log ("END -- wrapper exit code = {0}" -f $code)
exit $code
