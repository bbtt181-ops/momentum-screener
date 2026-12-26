"""
Watchlist Monitor entry point.

Run manually:
    python -m watchlist_monitor.run_monitor                 # auto-detect mode from current time
    python -m watchlist_monitor.run_monitor --mode intraday  # force intraday check
    python -m watchlist_monitor.run_monitor --mode eod        # force EOD confirmation pass
    python -m watchlist_monitor.run_monitor --dry-run          # override WATCHLIST_MONITOR_DRY_RUN=true for this run

This module is deliberately NOT coupled to daily_scan.py or app.py's SCAN
button (execution prompt section 24: "Do NOT couple it unnecessarily to
the full Momentum Scanner execution"). It only READS the scanner's most
recent output via scan_cache.load_last_scan() -- it never triggers a new
scan itself. Run the Momentum Scanner (dashboard SCAN button or
daily_scan.py) on whatever schedule you already use; run this Monitor
separately and more frequently during market hours.
"""

from __future__ import annotations

import argparse
import datetime as dt
import os
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent.parent  # repo root
sys.path.insert(0, str(SCRIPT_DIR))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(SCRIPT_DIR / ".env")

import scan_cache  # noqa: E402
from config import ScreenerConfig  # noqa: E402

from . import cloud_scan, lifecycle, lock, trading_calendar  # noqa: E402
from .alerts import send_email_alert, send_calendar_alert  # noqa: E402
from .config import MonitorConfig  # noqa: E402
from .logging_util import MonitorLogger  # noqa: E402
from .models import Setup, READY, TRIGGERED, CONFIRMED, EOD_CONFIRMED  # noqa: E402
from .quotes import fetch_quotes  # noqa: E402
from .state_store import StateStore  # noqa: E402

SCANNER_VERSION = "v1"  # bump only if the scanner's own methodology changes in a way that should split identity
SERVICE_ACCOUNT_PATH = SCRIPT_DIR / "adam-service-account.json"


def _scan_saved_at_utc(cached: dict) -> dt.datetime | None:
    """Resolve a trustworthy cache-save timestamp.

    Older scanner code stores a naive datetime in payload["scan_time"]. A naive
    datetime cannot safely be assigned a timezone, so for freshness checks we use
    the cache file mtime, which is an absolute OS timestamp. If scan_time is
    timezone-aware, use it directly.
    """
    scan_time = cached.get("scan_time")
    if isinstance(scan_time, dt.datetime) and scan_time.tzinfo is not None:
        return scan_time.astimezone(dt.timezone.utc)
    try:
        return dt.datetime.fromtimestamp(scan_cache.CACHE_PATH.stat().st_mtime, tz=dt.timezone.utc)
    except Exception:  # noqa: BLE001
        return None


def _eod_cache_freshness(cached: dict, max_age_minutes: int,
                         now_utc: dt.datetime | None = None,
                         now_ny: dt.datetime | None = None) -> tuple[bool, str]:
    saved_utc = _scan_saved_at_utc(cached)
    if saved_utc is None:
        return False, "STALE_SCAN_FOR_EOD: cache save time is unavailable"
    now_utc = now_utc or dt.datetime.now(dt.timezone.utc)
    now_ny = now_ny or trading_calendar.now_ny()
    saved_ny = saved_utc.astimezone(trading_calendar.NY_TZ)
    if saved_ny.date() != now_ny.date():
        return False, (
            f"STALE_SCAN_FOR_EOD: cache trading date {saved_ny.date()} != current NY trading date {now_ny.date()}"
        )
    age_minutes = max(0.0, (now_utc - saved_utc).total_seconds() / 60.0)
    if age_minutes > max_age_minutes:
        return False, (
            f"STALE_SCAN_FOR_EOD: cache age {age_minutes:.1f} min exceeds configured max {max_age_minutes} min"
        )
    return True, f"fresh EOD scan cache age={age_minutes:.1f} min"


def _alerts_complete(setup: Setup, monitor_cfg: MonitorConfig) -> bool:
    email_ok = (not monitor_cfg.enable_email_alerts) or setup.email_alert_sent
    calendar_ok = (not monitor_cfg.enable_calendar_alerts) or setup.calendar_alert_sent
    return email_ok and calendar_ok


def _finalize_confirmed_setups(active: dict[str, Setup], monitor_cfg: MonitorConfig, logger: MonitorLogger) -> None:
    """Remove EOD-confirmed setups from entry monitoring only after required trigger alerts are durable."""
    for setup in active.values():
        if setup.monitor_status != TRIGGERED or setup.eod_status != EOD_CONFIRMED:
            continue
        if _alerts_complete(setup, monitor_cfg):
            setup.monitor_status = CONFIRMED
            setup.terminal_reason = EOD_CONFIRMED
            setup.touch()
            logger.log(f"[{setup.ticker}] EOD_CONFIRMED finalized; leaving active entry-monitoring queue.")
        else:
            logger.log(f"[{setup.ticker}] EOD_CONFIRMED retained active because one or more trigger alerts are still pending retry.")



def _resolve_mode(explicit: str | None) -> str:
    if explicit:
        return explicit
    now = trading_calendar.now_ny()
    if trading_calendar.is_eod_window(now, MonitorConfig().market_close_hour_minute, MonitorConfig().eod_window_minutes):
        return "eod"
    if trading_calendar.is_market_hours(now, MonitorConfig().market_open_hour_minute, MonitorConfig().market_close_hour_minute):
        return "intraday"
    return "sync_only"  # outside market hours: still safe to ingest new READY setups / expire stale ones


def run_once(mode: str | None = None, dry_run_override: bool | None = None) -> lifecycle.CycleReport:
    monitor_cfg = MonitorConfig()
    if dry_run_override is not None:
        monitor_cfg.dry_run = dry_run_override

    logger = MonitorLogger(os.path.join(monitor_cfg.state_dir, "monitor_run.log"))
    resolved_mode = _resolve_mode(mode)
    report = lifecycle.CycleReport(run_started_at=dt.datetime.now(dt.timezone.utc).isoformat(),
                                    mode=resolved_mode, dry_run=monitor_cfg.dry_run)

    logger.log(f"Watchlist Monitor starting -- mode={resolved_mode}, dry_run={monitor_cfg.dry_run}")

    try:
        with lock.acquire(monitor_cfg.lock_path, monitor_cfg.lock_stale_seconds):
            _run_cycle(monitor_cfg, resolved_mode, report, logger)
    except lock.LockBusyError as e:
        logger.log(f"SKIPPED -- {e}")
        report.errors.append(str(e))
        return report
    except Exception as e:  # noqa: BLE001 - a single bad cycle must be logged, not crash the scheduler
        logger.log(f"ERROR -- unhandled exception: {e}")
        report.errors.append(str(e))
        return report

    logger.log(
        "Watchlist Monitor finished -- "
        f"ready_seen={report.ready_seen} new_ready={report.new_ready} "
        f"quotes_ok={report.quotes_ok} quotes_failed={report.quotes_failed} "
        f"triggers={report.triggers} extended={report.extended_before_trigger} "
        f"invalidated={report.invalidated} expired={report.expired} "
        f"eod_confirmed={report.eod_confirmed} eod_rejected={report.eod_rejected} "
        f"archived={report.archived} active_after={report.active_after} "
        f"errors={len(report.errors)}"
    )
    return report


def _run_cycle(monitor_cfg: MonitorConfig, mode: str, report: lifecycle.CycleReport, logger: MonitorLogger) -> None:
    scanner_cfg = ScreenerConfig()  # same defaults the dashboard/daily_scan.py use unless overridden there too

    cached = scan_cache.load_last_scan()
    if cloud_scan.enabled():
        # The daily scan runs in the cloud; use its newest result when it is
        # newer than the local cache (see cloud_scan.py).
        cloud_scan.refresh(monitor_cfg.state_dir, logger)
        local_saved = _scan_saved_at_utc(cached) if cached else None
        cached = cloud_scan.pick_newer(cached, local_saved, cloud_scan.load(monitor_cfg.state_dir))
    if cached is None:
        logger.log("No cached scan found (scan_cache.load_last_scan() returned None) -- nothing to monitor yet. "
                   "Run the Momentum Scanner (dashboard SCAN or daily_scan.py) at least once first.")
        return
    scan_results: list[dict] = cached["results"]
    scan_time = cached.get("scan_time")
    logger.log(f"Using cached scan from {scan_time} (source={cached.get('source')}), "
               f"{len(scan_results)} ticker result(s).")

    store = StateStore(monitor_cfg.state_dir)
    active = store.load_active()
    report.active_before = len(active)

    lifecycle.ingest_new_ready(scan_results, active, SCANNER_VERSION, report)
    lifecycle.refresh_scanner_fields(active, scan_results, SCANNER_VERSION, monitor_cfg, scanner_cfg)

    trackable = {sid: s for sid, s in active.items() if s.monitor_status in (READY, TRIGGERED)}

    if mode in ("intraday", "eod") and trackable:
        tickers = sorted({s.ticker for s in trackable.values()})
        report.quotes_requested = len(tickers)
        logger.log(f"Fetching live quotes for {len(tickers)} ticker(s): {', '.join(tickers)}")
        quotes = fetch_quotes(tickers, scanner_cfg)
        now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
        for setup in trackable.values():
            lifecycle.evaluate_price(setup, quotes.get(setup.ticker), now_iso, report)

    # Alert retry is state-driven, not transition-driven: any TRIGGERED setup
    # with an unsent enabled channel is retried on every cycle until that channel
    # succeeds. Channels already marked successful are never resent.
    for setup in [s for s in active.values() if s.monitor_status == TRIGGERED]:
        _send_trigger_alerts(setup, monitor_cfg, logger)

    by_setup_id_today = lifecycle.by_setup_id(scan_results, SCANNER_VERSION)
    today_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    if mode == "eod":
        fresh, freshness_detail = _eod_cache_freshness(cached, monitor_cfg.max_eod_scan_age_minutes)
        if not fresh:
            logger.log(freshness_detail + " -- EOD confirmation skipped; setup state preserved.")
            for setup in [s for s in active.values() if s.monitor_status == TRIGGERED]:
                report.add(lifecycle.CycleEvent(setup.setup_id, setup.ticker, "stale_scan_for_eod", freshness_detail))
        else:
            logger.log(f"EOD cache freshness check passed: {freshness_detail}")
            for setup in [s for s in active.values() if s.monitor_status == TRIGGERED]:
                lifecycle.evaluate_eod(setup, by_setup_id_today.get(setup.setup_id), today_iso, report)

    _finalize_confirmed_setups(active, monitor_cfg, logger)

    today_date = trading_calendar.now_ny().date()
    for setup in [s for s in active.values() if s.monitor_status == READY]:
        r = by_setup_id_today.get(setup.setup_id)
        daily_df = r.get("daily_df") if r else None
        lifecycle.evaluate_expiration(setup, daily_df, today_date, monitor_cfg, report)

    lifecycle.archive_terminal(active, store, monitor_cfg.dry_run, report)

    report.active_after = len(active)
    store.save_active(active, dry_run=monitor_cfg.dry_run)


def _send_trigger_alerts(setup: Setup, monitor_cfg: MonitorConfig, logger: MonitorLogger) -> None:
    if monitor_cfg.enable_email_alerts and not setup.email_alert_sent:
        sender = os.environ.get("GMAIL_SENDER_ADDRESS")
        password = os.environ.get("GMAIL_APP_PASSWORD")
        recipient = os.environ.get("ALERT_RECIPIENT_ADDRESS")
        sent, msg = send_email_alert(setup, SCANNER_VERSION, sender, password, recipient, monitor_cfg.dry_run)
        logger.log(f"[{setup.ticker}] email alert: {msg}")
        if sent:
            setup.email_alert_sent = True
            setup.email_alert_timestamp = dt.datetime.now(dt.timezone.utc).isoformat()

    if monitor_cfg.enable_calendar_alerts and not setup.calendar_alert_sent:
        sent, msg, event_id = send_calendar_alert(
            setup, SCANNER_VERSION, monitor_cfg.calendar_id, SERVICE_ACCOUNT_PATH,
            monitor_cfg.calendar_reminder_minutes, monitor_cfg.dry_run,
            auth_mode=monitor_cfg.calendar_auth_mode,
            oauth_client_secret_path=monitor_cfg.oauth_client_secret_path,
            oauth_token_path=monitor_cfg.oauth_token_path,
        )
        logger.log(f"[{setup.ticker}] calendar alert: {msg}")
        if sent:
            setup.calendar_alert_sent = True
            setup.calendar_alert_timestamp = dt.datetime.now(dt.timezone.utc).isoformat()
            setup.calendar_event_id = event_id


def main() -> int:
    parser = argparse.ArgumentParser(description="Momentum Screener Watchlist Monitor")
    parser.add_argument("--mode", choices=["intraday", "eod", "sync_only"], default=None,
                         help="Force a mode instead of auto-detecting from the current NY time.")
    parser.add_argument("--dry-run", action="store_true", default=None,
                         help="Force DRY_RUN=true for this invocation regardless of the .env setting.")
    args = parser.parse_args()

    report = run_once(mode=args.mode, dry_run_override=True if args.dry_run else None)
    return 0 if not report.errors else 1


if __name__ == "__main__":
    raise SystemExit(main())
