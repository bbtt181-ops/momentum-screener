"""
Lifecycle engine for the Watchlist Monitor.

This module NEVER recomputes First Leg / VCP / Higher Low / Resistance /
Ideal Entry / Stop / Setup Score / breakout logic. It only:
  1. Recognizes READY setups the scanner already produced.
  2. Tracks a stable Setup ID for each one over time.
  3. Evaluates transitions using scanner-owned fields (ideal_entry, stop,
     atr, status, consolidation.invalidated) plus a live price the Monitor
     fetches itself.

See models.py for the state constants and the Setup record, and
config.MonitorConfig for all tunable thresholds.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass, field

from . import trading_calendar
from .models import (
    Setup, READY, TRIGGERED, EXTENDED, INVALIDATED, EXPIRED, ARCHIVED,
    TERMINAL_STATES, EOD_CONFIRMED, EOD_REJECTED, CONFIRMED,
)


@dataclass
class CycleEvent:
    setup_id: str
    ticker: str
    kind: str          # e.g. "new_ready", "triggered", "invalidated", "extended", "expired", "eod_confirmed", ...
    detail: str = ""


@dataclass
class CycleReport:
    run_started_at: str
    mode: str  # "intraday" | "eod" | "sync_only"
    dry_run: bool
    ready_seen: int = 0
    active_before: int = 0
    active_after: int = 0
    new_ready: int = 0
    quotes_requested: int = 0
    quotes_ok: int = 0
    quotes_failed: int = 0
    triggers: int = 0
    extended_before_trigger: int = 0
    invalidated: int = 0
    expired: int = 0
    eod_confirmed: int = 0
    eod_rejected: int = 0
    archived: int = 0
    errors: list[str] = field(default_factory=list)
    events: list[CycleEvent] = field(default_factory=list)

    def add(self, event: CycleEvent) -> None:
        self.events.append(event)


def _now_iso() -> str:
    return dt.datetime.now(dt.timezone.utc).isoformat()


def by_setup_id(scan_results: list[dict], scanner_version: str) -> dict[str, dict]:
    """
    Maps setup_id -> scan_result for every OK result that has enough
    information to compute a setup_id (i.e. went through First Leg
    detection at all). Includes ALL statuses, not just READY, so an
    already-TRIGGERED setup keeps getting its ideal_entry/stop/score
    refreshed from the scanner even on a day its status text has moved on
    to BREAKOUT/EXTENDED/WATCH/REJECTED.
    """
    from .models import make_setup_id
    out: dict[str, dict] = {}
    for r in scan_results:
        if not r.get("ok"):
            continue
        if not r.get("first_leg", {}).get("confirmed"):
            continue
        setup_id, _basis = make_setup_id(r["ticker"], r, scanner_version)
        out[setup_id] = r
    return out


def ingest_new_ready(scan_results: list[dict], active: dict[str, Setup],
                      scanner_version: str, report: CycleReport) -> None:
    """Section 6: create a tracked Setup for every READY result not already tracked."""
    now_iso = _now_iso()
    trading_day_iso = trading_calendar.now_ny().date().isoformat()
    for r in scan_results:
        if not r.get("ok") or r.get("status") != READY:
            continue
        report.ready_seen += 1
        from .models import make_setup_id
        setup_id, _basis = make_setup_id(r["ticker"], r, scanner_version)
        if setup_id in active:
            continue
        setup = Setup.from_scan_result(r["ticker"], r, scanner_version, now_iso, trading_day_iso)
        active[setup_id] = setup
        report.new_ready += 1
        report.add(CycleEvent(setup_id, r["ticker"], "new_ready", f"first seen READY on {trading_day_iso}"))


def refresh_scanner_fields(active: dict[str, Setup], scan_results: list[dict],
                            scanner_version: str, monitor_cfg, scanner_cfg) -> None:
    """Re-copies scanner-owned fields onto every currently-tracked setup, and recomputes max_chase_price."""
    by_id = by_setup_id(scan_results, scanner_version)
    multiplier = monitor_cfg.max_chase_atr_multiplier(scanner_cfg)
    for setup_id, setup in active.items():
        r = by_id.get(setup_id)
        if r is None:
            continue
        setup.refresh_scanner_fields(r)
        if setup.ideal_entry is not None and setup.atr is not None:
            setup.max_chase_price = setup.ideal_entry + multiplier * setup.atr


def evaluate_price(setup: Setup, live_price: float | None, now_iso: str, report: CycleReport) -> str:
    """
    Updates last/previous observed price and evaluates READY/TRIGGERED
    price-based transitions. Returns a short outcome string (also used by
    tests). Never mutates monitor_status for a setup already in a
    terminal state.
    """
    if setup.monitor_status in TERMINAL_STATES:
        return "already_terminal"

    if live_price is None:
        setup.consecutive_quote_failures += 1
        setup.quote_stale = True
        setup.last_checked_at = now_iso
        setup.touch()
        report.quotes_failed += 1
        report.add(CycleEvent(setup.setup_id, setup.ticker, "quote_failure",
                               f"{setup.consecutive_quote_failures} consecutive failure(s)"))
        return "quote_failure"

    report.quotes_ok += 1
    is_first_observation = setup.previous_observed_price is None
    previous_price = setup.previous_observed_price

    setup.previous_observed_price = setup.last_price if setup.last_price is not None else live_price
    setup.last_price = live_price
    setup.last_checked_at = now_iso
    setup.quote_stale = False
    setup.consecutive_quote_failures = 0
    setup.touch()

    # --- Invalidation takes priority over triggering, at every stage ---
    if setup.stop is not None and live_price <= setup.stop:
        prior_status = setup.monitor_status
        setup.monitor_status = INVALIDATED
        setup.invalidation_timestamp = now_iso
        setup.invalidation_price = live_price
        setup.invalidation_reason = (
            "Price fell back to/through the scanner's Recommended Stop after triggering."
            if prior_status == TRIGGERED else
            "Price reached/breached the scanner's Recommended Stop before an actionable trigger."
        )
        report.invalidated += 1
        report.add(CycleEvent(setup.setup_id, setup.ticker, "invalidated",
                               f"price {live_price} <= stop {setup.stop}"))
        return "invalidated"

    if setup.monitor_status == TRIGGERED:
        return "no_change"

    if setup.monitor_status != READY:
        return "no_change"

    if setup.ideal_entry is None:
        return "no_change"  # cannot evaluate a trigger without an Ideal Entry -- logged upstream as a data issue

    if is_first_observation:
        setup.first_observation_already_above_entry = live_price >= setup.ideal_entry
        crossed = setup.first_observation_already_above_entry
        # Documented decision (execution prompt section 7): when the very
        # first observation is already at/above Ideal Entry, this is
        # treated as an immediate actionable trigger rather than silently
        # waiting for a future crossing that may never occur if price
        # never dips back below entry first. The flag above is persisted
        # so this path is always visible in state, logs, and the alert
        # itself -- never indistinguishable from an ordinary crossing.
    else:
        crossed = previous_price is not None and previous_price < setup.ideal_entry <= live_price

    if not crossed:
        return "no_change"

    if setup.max_chase_price is not None and live_price > setup.max_chase_price:
        setup.monitor_status = EXTENDED
        setup.terminal_reason = "EXTENDED"
        report.extended_before_trigger += 1
        report.add(CycleEvent(setup.setup_id, setup.ticker, "extended_before_trigger",
                               f"price {live_price} > max_chase {setup.max_chase_price}"))
        return "extended_before_trigger"

    setup.monitor_status = TRIGGERED
    setup.intraday_trigger = True
    setup.trigger_price = live_price
    setup.triggered_at = now_iso
    report.triggers += 1
    report.add(CycleEvent(setup.setup_id, setup.ticker, "triggered",
                           f"price {live_price} crossed ideal_entry {setup.ideal_entry}"
                           + (" (already above on first observation)" if setup.first_observation_already_above_entry else "")))
    return "triggered"


def evaluate_eod(setup: Setup, scan_result_today: dict | None, today_iso: str, report: CycleReport) -> str:
    """
    Section 12: near-close validation for a TRIGGERED setup, reusing the
    scanner's OWN status/consolidation output from that day's scan -- no
    new breakout criteria are introduced here. Runs at most once per
    calendar day per setup (idempotent via eod_checked_at).
    """
    if setup.monitor_status != TRIGGERED:
        return "not_applicable"
    if setup.eod_checked_at is not None and setup.eod_checked_at[:10] == today_iso[:10]:
        return "already_checked_today"
    if scan_result_today is None:
        return "no_scan_result"

    setup.eod_checked_at = today_iso
    setup.touch()
    status_today = scan_result_today.get("status")
    consolidation = scan_result_today.get("consolidation") or {}

    if consolidation.get("invalidated") or status_today == "REJECTED":
        setup.monitor_status = INVALIDATED
        setup.invalidation_timestamp = today_iso
        setup.invalidation_price = scan_result_today.get("price")
        setup.invalidation_reason = (
            consolidation.get("invalidation_reason")
            or "Scanner status REJECTED at end-of-day confirmation."
        )
        setup.eod_status = EOD_REJECTED
        report.invalidated += 1
        report.eod_rejected += 1
        report.add(CycleEvent(setup.setup_id, setup.ticker, "eod_invalidated", setup.invalidation_reason))
        return "eod_invalidated"

    if status_today == "BREAKOUT":
        setup.eod_status = EOD_CONFIRMED
        report.eod_confirmed += 1
        report.add(CycleEvent(setup.setup_id, setup.ticker, "eod_confirmed",
                              "scanner status BREAKOUT at close; awaiting alert completion before archival"))
        return "eod_confirmed"

    # Conservative default: anything else (still WATCH/READY/EXTENDED per
    # the scanner's own daily re-evaluation) is recorded as not-yet/not
    # confirmed WITHOUT forcing INVALIDATED -- the hard restriction is "do
    # not invent new breakout criteria", and a same-day non-confirmation
    # is not the same as the scanner declaring the setup invalid.
    setup.eod_status = EOD_REJECTED
    report.eod_rejected += 1
    report.add(CycleEvent(setup.setup_id, setup.ticker, "eod_not_confirmed",
                           f"scanner status was '{status_today}' at close, not BREAKOUT"))
    return "eod_not_confirmed"


def evaluate_expiration(setup: Setup, daily_df, today_date, monitor_cfg, report: CycleReport) -> str:
    """Section 14: READY-only. Uses real trading sessions via trading_calendar, not naive calendar days."""
    if setup.monitor_status != READY:
        return "not_applicable"
    if not setup.first_seen_ready_trading_day:
        return "unknown_start"

    days, method = trading_calendar.trading_days_between(daily_df, setup.first_seen_ready_trading_day, today_date)
    if days >= monitor_cfg.max_ready_trading_days:
        setup.monitor_status = EXPIRED
        setup.expired_at = _now_iso()
        setup.terminal_reason = "EXPIRED"
        report.expired += 1
        report.add(CycleEvent(setup.setup_id, setup.ticker, "expired",
                               f"{days} trading day(s) ({method}) >= max {monitor_cfg.max_ready_trading_days}"))
        return "expired"
    return "not_yet"


def archive_terminal(active: dict[str, Setup], store, dry_run: bool, report: CycleReport) -> None:
    """Moves every setup in a terminal state out of `active` and into the archive (idempotent)."""
    terminal_ids = [sid for sid, s in active.items() if s.monitor_status in TERMINAL_STATES]
    for sid in terminal_ids:
        setup = active[sid]
        setup.archived_at = _now_iso()
        wrote = store.archive(setup, dry_run=dry_run)
        if wrote:
            report.archived += 1
            report.add(CycleEvent(sid, setup.ticker, "archived", f"terminal_reason={setup.terminal_reason}"))
        if not dry_run:
            del active[sid]
