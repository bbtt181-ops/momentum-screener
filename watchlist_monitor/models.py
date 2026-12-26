"""
Data model for a monitored Watchlist setup, and the Setup ID rule.

Nothing here computes trading logic (First Leg / VCP / Ideal Entry / Stop /
Setup Score) -- those numbers are always taken as-is from a scan result
dict produced by scanner.scan_ticker() / scan_ticker_from_df(). This module
only defines how the Monitor identifies and remembers a setup over time.
"""

from __future__ import annotations

import dataclasses
import datetime as dt
from dataclasses import dataclass, field
from typing import Any


# ----------------------------------------------------------------------
# Lifecycle states (execution prompt section 5)
# ----------------------------------------------------------------------
READY = "READY"
TRIGGERED = "TRIGGERED"
EXTENDED = "EXTENDED"
INVALIDATED = "INVALIDATED"
EXPIRED = "EXPIRED"
ARCHIVED = "ARCHIVED"
CONFIRMED = "CONFIRMED"

TERMINAL_STATES = {EXTENDED, INVALIDATED, EXPIRED, CONFIRMED, ARCHIVED}
ACTIVE_STATES = {READY, TRIGGERED}

VALID_STATES = {READY, TRIGGERED, EXTENDED, INVALIDATED, EXPIRED, CONFIRMED, ARCHIVED}

# Sub-states of TRIGGERED (section 12): the first intraday crossing is
# informational; EOD_CONFIRMED / EOD_REJECTED record the near-close
# validation against the scanner's OWN breakout/extended logic. These are
# stored as fields on the Setup record, not as separate top-level states,
# so "TRIGGERED" always means "watch this one closely" regardless of which
# sub-phase it is in.
INTRADAY_TRIGGER = "INTRADAY_TRIGGER"
EOD_CONFIRMED = "EOD_CONFIRMED"
EOD_REJECTED = "EOD_REJECTED"


def make_setup_id(ticker: str, scan_result: dict, scanner_version: str = "v1") -> str:
    """
    Deterministic Setup ID = Ticker + Scanner + First-Leg-Date + Setup-Version.

    Rationale (execution prompt section 18): the same ticker can produce
    multiple distinct setups over time (a First Leg months ago is a
    different setup from a fresh one forming now), so the ticker alone is
    not a stable identity. The First Leg date is the most stable anchor
    the scanner already computes for "which trend/setup this is" (see
    patterns/first_leg.py + scanner.py's `first_leg.date` field) -- it
    does not change from scan to scan for the same underlying setup the
    way `as_of` (today's date) or `consolidation.start_date` (which can
    shift slightly as a consolidation is still forming) would.

    Fallback: if first_leg.date is somehow missing (should not happen for
    a READY/TRIGGERED result, since READY requires a confirmed First Leg
    per scoring/status.py), fall back to the consolidation start date, and
    finally to the scan's `as_of` date -- always documented via the
    `id_basis` field so a degraded fallback is visible, never silent.
    """
    first_leg = scan_result.get("first_leg") or {}
    consolidation = scan_result.get("consolidation") or {}

    first_leg_date = first_leg.get("date")
    if first_leg_date is not None:
        basis = "first_leg_date"
        anchor = str(first_leg_date)
    elif consolidation.get("start_date") is not None:
        basis = "consolidation_start_date"
        anchor = str(consolidation.get("start_date"))
    else:
        basis = "as_of_fallback"
        anchor = str(scan_result.get("as_of"))

    setup_id = f"{ticker}__{scanner_version}__{anchor}"
    return setup_id, basis  # type: ignore[return-value]


@dataclass
class Setup:
    """
    One monitored setup. Everything under `scanner_snapshot` is copied
    verbatim from the scanner's own result dict at the time the row was
    last refreshed -- the Monitor never recomputes or overrides Ideal
    Entry, Stop, Setup Score, VCP, First Leg, or breakout fields.
    """

    setup_id: str
    id_basis: str
    ticker: str
    scanner_version: str

    monitor_status: str  # one of the lifecycle states above

    # Scanner-owned fields, copied at each sync (never recomputed here)
    setup_score: float | None = None
    grade: str | None = None
    ideal_entry: float | None = None
    resistance: float | None = None
    stop: float | None = None
    stop_method: str | None = None
    stop_pct: float | None = None
    atr: float | None = None
    first_leg_date: str | None = None
    consolidation_start_date: str | None = None
    consolidation_days: int | None = None
    scanner_status_as_of: str | None = None  # scanner's own status string on the day it was last seen READY

    # Monitor-owned tracking fields
    first_seen_ready_at: str | None = None       # ISO timestamp, first time this Setup ID was observed READY
    first_seen_ready_trading_day: str | None = None  # ISO date (America/New_York trading date)
    max_chase_price: float | None = None

    previous_observed_price: float | None = None
    last_price: float | None = None
    last_checked_at: str | None = None
    quote_stale: bool = False
    consecutive_quote_failures: int = 0

    intraday_trigger: bool = False
    trigger_price: float | None = None
    triggered_at: str | None = None
    first_observation_already_above_entry: bool = False  # documents section 7's explicit edge case

    eod_status: str | None = None  # None | EOD_CONFIRMED | EOD_REJECTED
    eod_checked_at: str | None = None

    invalidation_timestamp: str | None = None
    invalidation_price: float | None = None
    invalidation_reason: str | None = None

    expired_at: str | None = None

    email_alert_sent: bool = False
    email_alert_timestamp: str | None = None
    calendar_alert_sent: bool = False
    calendar_alert_timestamp: str | None = None
    calendar_event_id: str | None = None

    terminal_reason: str | None = None  # INVALIDATED | EXPIRED | EXTENDED | COMPLETED | MANUALLY_CLOSED
    archived_at: str | None = None

    created_at: str = field(default_factory=lambda: dt.datetime.now(dt.timezone.utc).isoformat())
    updated_at: str = field(default_factory=lambda: dt.datetime.now(dt.timezone.utc).isoformat())

    def touch(self) -> None:
        self.updated_at = dt.datetime.now(dt.timezone.utc).isoformat()

    def to_dict(self) -> dict[str, Any]:
        return dataclasses.asdict(self)

    @staticmethod
    def from_dict(d: dict[str, Any]) -> "Setup":
        # Tolerate old/partial records (schema additions over time) by only
        # passing through known fields -- an unknown/missing key must never
        # crash the Monitor on load.
        known = {f.name for f in dataclasses.fields(Setup)}
        filtered = {k: v for k, v in d.items() if k in known}
        return Setup(**filtered)

    @classmethod
    def from_scan_result(cls, ticker: str, scan_result: dict, scanner_version: str,
                          now_iso: str, trading_day_iso: str) -> "Setup":
        setup_id, basis = make_setup_id(ticker, scan_result, scanner_version)
        first_leg = scan_result.get("first_leg") or {}
        consolidation = scan_result.get("consolidation") or {}
        return cls(
            setup_id=setup_id,
            id_basis=basis,
            ticker=ticker,
            scanner_version=scanner_version,
            monitor_status=READY,
            setup_score=scan_result.get("setup_score"),
            grade=scan_result.get("grade"),
            ideal_entry=scan_result.get("ideal_entry"),
            resistance=scan_result.get("resistance"),
            stop=scan_result.get("stop"),
            stop_method=scan_result.get("stop_method"),
            stop_pct=scan_result.get("stop_pct"),
            atr=scan_result.get("atr"),
            first_leg_date=str(first_leg.get("date")) if first_leg.get("date") is not None else None,
            consolidation_start_date=str(consolidation.get("start_date")) if consolidation.get("start_date") is not None else None,
            consolidation_days=consolidation.get("days"),
            scanner_status_as_of=str(scan_result.get("as_of")),
            first_seen_ready_at=now_iso,
            first_seen_ready_trading_day=trading_day_iso,
        )

    def refresh_scanner_fields(self, scan_result: dict) -> None:
        """
        Re-copies the scanner's own current fields onto an existing Setup
        record (called every sync, whether or not a transition happens),
        so Ideal Entry / Stop / Score always reflect the scanner's latest
        run -- never a stale value from when the setup was first seen.
        """
        self.setup_score = scan_result.get("setup_score", self.setup_score)
        self.grade = scan_result.get("grade", self.grade)
        self.ideal_entry = scan_result.get("ideal_entry", self.ideal_entry)
        self.resistance = scan_result.get("resistance", self.resistance)
        self.stop = scan_result.get("stop", self.stop)
        self.stop_method = scan_result.get("stop_method", self.stop_method)
        self.stop_pct = scan_result.get("stop_pct", self.stop_pct)
        self.atr = scan_result.get("atr", self.atr)
        self.consolidation_days = (scan_result.get("consolidation") or {}).get("days", self.consolidation_days)
        self.scanner_status_as_of = str(scan_result.get("as_of"))
        self.touch()
