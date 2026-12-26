"""
Configuration for the Watchlist Monitor.

This is intentionally a SEPARATE dataclass from config.ScreenerConfig (the
scanner's own config). The Monitor does not add fields to ScreenerConfig
and does not change any scanner threshold -- it only reads scanner outputs
(ideal_entry, stop, atr, setup_score, status, ...) and adds its own
monitoring-only configuration on top.

All values can be overridden via environment variables (loaded the same
way daily_scan.py / scan_watchdog.py already load .env), so no code edit
is required to tune behavior.
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field


def _env_bool(name: str, default: bool) -> bool:
    val = os.environ.get(name)
    if val is None:
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


def _env_float(name: str, default: float) -> float:
    val = os.environ.get(name)
    try:
        return float(val) if val is not None else default
    except ValueError:
        return default


def _env_int(name: str, default: int) -> int:
    val = os.environ.get(name)
    try:
        return int(val) if val is not None else default
    except ValueError:
        return default


def _env_str(name: str, default: str) -> str:
    val = os.environ.get(name)
    return val if val is not None else default


@dataclass
class MonitorConfig:
    # ------------------------------------------------------------------
    # Safety switches
    # ------------------------------------------------------------------
    # DRY_RUN: read real data, evaluate real transitions, log what WOULD
    # happen -- but never write state, never send email, never touch
    # Calendar. Defaults to True so a fresh checkout is safe by default;
    # must be explicitly set to false (WATCHLIST_MONITOR_DRY_RUN=false)
    # to go live.
    dry_run: bool = field(default_factory=lambda: _env_bool("WATCHLIST_MONITOR_DRY_RUN", True))

    enable_email_alerts: bool = field(default_factory=lambda: _env_bool("WATCHLIST_MONITOR_ENABLE_EMAIL", True))
    enable_calendar_alerts: bool = field(default_factory=lambda: _env_bool("WATCHLIST_MONITOR_ENABLE_CALENDAR", True))

    # ------------------------------------------------------------------
    # Maximum Chase
    # ------------------------------------------------------------------
    # The scanner ALREADY computes an extension threshold for its own
    # EXTENDED status: ideal_entry + cfg.max_extension_atr * ATR (see
    # scoring/entry_stop.py: compute_ideal_entry). Rather than inventing a
    # second, competing definition of "too far past entry", the Monitor's
    # Maximum Chase Price reuses that exact same scanner-computed
    # threshold by default. This is intentional: a stock the scanner
    # itself would already grade EXTENDED should not get a fresh
    # "actionable" trigger from the Monitor.
    #
    # An optional independent multiplier is provided ONLY for the case
    # where a user wants the Monitor's chase tolerance to differ from the
    # scanner's own (e.g. a tighter intraday chase limit). Defaults to
    # matching the scanner (multiplier = 1.0, i.e. no change) so behavior
    # out of the box is identical to the scanner's own EXTENDED logic.
    max_chase_atr_multiplier_override: float | None = field(
        default_factory=lambda: (
            _env_float("WATCHLIST_MONITOR_MAX_CHASE_ATR_MULTIPLIER", -1.0)
            if os.environ.get("WATCHLIST_MONITOR_MAX_CHASE_ATR_MULTIPLIER") is not None
            else None
        )
    )

    # ------------------------------------------------------------------
    # Expiration
    # ------------------------------------------------------------------
    # A READY setup that never triggers and never invalidates should not
    # sit on the active Watchlist forever. Counted in TRADING sessions
    # (via trading_calendar.trading_days_between), not naive calendar
    # days, per the execution prompt's explicit requirement.
    max_ready_trading_days: int = field(default_factory=lambda: _env_int("WATCHLIST_MONITOR_MAX_READY_DAYS", 20))

    # ------------------------------------------------------------------
    # Scheduling / market hours (America/New_York is authoritative for
    # all market-session logic; Israel time is display-only, never used
    # for decisions -- see trading_calendar.py)
    # ------------------------------------------------------------------
    market_open_hour_minute: tuple[int, int] = (9, 30)
    market_close_hour_minute: tuple[int, int] = (16, 0)
    # EOD validation window: run the near-close confirmation pass inside
    # the last N minutes of the session, so it reflects a price close to
    # the real closing print without needing to run exactly at 16:00:00.
    eod_window_minutes: int = field(default_factory=lambda: _env_int("WATCHLIST_MONITOR_EOD_WINDOW_MINUTES", 15))
    # EOD confirmation is allowed only when the scanner cache was saved
    # recently enough. This prevents an old morning/previous-day scan from
    # being treated as a near-close validation.
    max_eod_scan_age_minutes: int = field(default_factory=lambda: _env_int("WATCHLIST_MONITOR_MAX_EOD_SCAN_AGE_MINUTES", 20))

    # ------------------------------------------------------------------
    # Persistence paths (local files, next to this package -- same
    # philosophy as scan_cache.py: plain files, not a database, atomic
    # writes, never raise on read of a missing/corrupt file)
    # ------------------------------------------------------------------
    state_dir: str = field(default_factory=lambda: _env_str(
        "WATCHLIST_MONITOR_STATE_DIR",
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".watchlist_state"),
    ))

    # ------------------------------------------------------------------
    # Calendar
    # ------------------------------------------------------------------
    # Reuses the SAME service account already used by ibd_universe.py /
    # adam_log.py (adam-service-account.json) -- no new credential type
    # introduced. Requires two one-time manual actions documented in
    # docs/WATCHLIST_MONITOR.md:
    #   1. Enable the Google Calendar API on the same GCP project.
    #   2. Share a calendar (existing or newly created BY THE USER, never
    #      auto-created by this code) with the service account's email,
    #      with "Make changes to events" permission, and put its Calendar
    #      ID into .env as WATCHLIST_MONITOR_CALENDAR_ID.
    # If that env var is empty, Calendar alerts are skipped and logged --
    # never silently pointed at some default/primary calendar the user
    # didn't choose.
    calendar_id: str = field(default_factory=lambda: _env_str("WATCHLIST_MONITOR_CALENDAR_ID", ""))
    calendar_reminder_minutes: int = field(default_factory=lambda: _env_int("WATCHLIST_MONITOR_CALENDAR_REMINDER_MIN", 10))

    # "service_account" (default, zero new consent flow, reuses
    # adam-service-account.json -- see docs/WATCHLIST_MONITOR.md section
    # "Google Calendar setup" for its documented reliability caveat) or
    # "oauth_user" (recommended for production -- see calendar_oauth.py
    # and authorize_google_calendar.py; a one-time browser consent as
    # YOUR OWN Google account, after which events are created directly on
    # your real primary calendar with guaranteed native reminders, no
    # calendar-sharing step needed).
    calendar_auth_mode: str = field(default_factory=lambda: _env_str("WATCHLIST_MONITOR_CALENDAR_AUTH_MODE", "service_account"))
    oauth_client_secret_path: str = field(default_factory=lambda: _env_str("WATCHLIST_MONITOR_OAUTH_CLIENT_SECRET", ""))
    oauth_token_path: str = field(default_factory=lambda: _env_str(
        "WATCHLIST_MONITOR_OAUTH_TOKEN_PATH",
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".watchlist_state", "calendar_oauth_token.json"),
    ))

    # ------------------------------------------------------------------
    # Concurrency
    # ------------------------------------------------------------------
    lock_path: str = field(default_factory=lambda: _env_str(
        "WATCHLIST_MONITOR_LOCK_PATH",
        os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".watchlist_state", "monitor.lock"),
    ))
    lock_stale_seconds: int = field(default_factory=lambda: _env_int("WATCHLIST_MONITOR_LOCK_STALE_SECONDS", 900))

    def max_chase_atr_multiplier(self, scanner_cfg) -> float:
        """
        Resolves the effective ATR multiplier used for Maximum Chase.
        Defaults to the scanner's own cfg.max_extension_atr (see class
        docstring above) unless explicitly overridden via env var.
        """
        if self.max_chase_atr_multiplier_override is not None and self.max_chase_atr_multiplier_override >= 0:
            return self.max_chase_atr_multiplier_override
        return float(getattr(scanner_cfg, "max_extension_atr", 1.5))


DEFAULT_MONITOR_CONFIG = MonitorConfig()
