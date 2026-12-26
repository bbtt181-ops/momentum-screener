"""
Run with:  python -m pytest watchlist_monitor/tests/ -v

These tests exercise lifecycle.py and models.py directly against synthetic
fixtures (no network, no real scanner run, no real credentials) -- exactly
the "Testing" section of the execution prompt (section 28):
trigger tests, state tests, duplicate tests, and failure tests.
"""

from __future__ import annotations

import datetime as dt

import pytest

from watchlist_monitor.config import MonitorConfig
from watchlist_monitor.lifecycle import (
    CycleReport, ingest_new_ready, refresh_scanner_fields, evaluate_price,
    evaluate_eod, evaluate_expiration, archive_terminal, by_setup_id,
)
from watchlist_monitor.models import Setup, make_setup_id, READY, TRIGGERED, EXTENDED, INVALIDATED, EXPIRED
from watchlist_monitor.tests.fixtures import make_scan_result


class FakeScannerConfig:
    max_extension_atr = 1.5


def _report(mode="intraday", dry_run=False) -> CycleReport:
    return CycleReport(run_started_at=dt.datetime.now(dt.timezone.utc).isoformat(), mode=mode, dry_run=dry_run)


def _ready_setup(**kwargs) -> tuple[Setup, dict]:
    r = make_scan_result(**kwargs)
    setup_id, basis = make_setup_id(r["ticker"], r)
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    setup = Setup.from_scan_result(r["ticker"], r, "v1", now_iso, "2026-01-20")
    setup.max_chase_price = setup.ideal_entry + 1.5 * setup.atr
    return setup, r


# ---------------------------------------------------------------------
# Setup ID
# ---------------------------------------------------------------------

def test_setup_id_is_stable_across_identical_first_leg_date():
    r1 = make_scan_result(ticker="ABC", first_leg_date="2026-01-05")
    r2 = make_scan_result(ticker="ABC", first_leg_date="2026-01-05", as_of="2026-01-21", price=99.0)
    id1, _ = make_setup_id("ABC", r1)
    id2, _ = make_setup_id("ABC", r2)
    assert id1 == id2, "same ticker + same First Leg date must resolve to the same Setup ID across scans"


def test_setup_id_differs_for_a_new_first_leg():
    r1 = make_scan_result(ticker="ABC", first_leg_date="2026-01-05")
    r2 = make_scan_result(ticker="ABC", first_leg_date="2026-03-01")  # a later, distinct trend
    id1, _ = make_setup_id("ABC", r1)
    id2, _ = make_setup_id("ABC", r2)
    assert id1 != id2, "a new First Leg for the same ticker must be a different Setup ID"


# ---------------------------------------------------------------------
# Ingestion
# ---------------------------------------------------------------------

def test_ingest_creates_new_ready_setup_once():
    r = make_scan_result(ticker="NVDA", status="READY")
    active: dict = {}
    report = _report()
    ingest_new_ready([r], active, "v1", report)
    assert len(active) == 1
    assert report.new_ready == 1
    setup = next(iter(active.values()))
    assert setup.monitor_status == READY
    assert setup.ticker == "NVDA"

    # Running ingestion again with the SAME scan result must not duplicate.
    report2 = _report()
    ingest_new_ready([r], active, "v1", report2)
    assert len(active) == 1
    assert report2.new_ready == 0


def test_ingest_ignores_non_ready_statuses():
    r = make_scan_result(status="WATCH")
    active: dict = {}
    report = _report()
    ingest_new_ready([r], active, "v1", report)
    assert len(active) == 0


# ---------------------------------------------------------------------
# Trigger tests (section 28)
# ---------------------------------------------------------------------

def test_price_below_ideal_entry_no_trigger():
    setup, _ = _ready_setup(ideal_entry=100.0, stop=95.0, price=98.0)
    setup.previous_observed_price = 97.0
    setup.last_price = 98.0
    report = _report()
    outcome = evaluate_price(setup, 99.0, "2026-01-20T15:00:00", report)
    assert outcome == "no_change"
    assert setup.monitor_status == READY
    assert report.triggers == 0


def test_price_exactly_at_ideal_entry_triggers():
    setup, _ = _ready_setup(ideal_entry=100.0, stop=95.0)
    setup.previous_observed_price = 99.5
    setup.last_price = 99.5
    report = _report()
    outcome = evaluate_price(setup, 100.0, "2026-01-20T15:00:00", report)
    assert outcome == "triggered"
    assert setup.monitor_status == TRIGGERED
    assert setup.trigger_price == 100.0
    assert report.triggers == 1


def test_price_crosses_ideal_entry_triggers():
    setup, _ = _ready_setup(ideal_entry=100.0, stop=95.0)
    setup.previous_observed_price = 98.0
    setup.last_price = 99.0
    report = _report()
    outcome = evaluate_price(setup, 101.0, "2026-01-20T15:00:00", report)
    assert outcome == "triggered"
    assert setup.monitor_status == TRIGGERED
    assert setup.first_observation_already_above_entry is False


def test_first_observation_already_above_entry_is_flagged_and_triggers():
    """Section 7's explicit edge case: no prior observed price at all."""
    setup, _ = _ready_setup(ideal_entry=100.0, stop=95.0)
    assert setup.previous_observed_price is None
    report = _report()
    outcome = evaluate_price(setup, 103.0, "2026-01-20T15:00:00", report)
    assert outcome == "triggered"
    assert setup.first_observation_already_above_entry is True
    assert setup.monitor_status == TRIGGERED


def test_price_above_maximum_chase_before_trigger_becomes_extended():
    setup, _ = _ready_setup(ideal_entry=100.0, stop=95.0, atr=2.0)
    setup.max_chase_price = 100.0 + 1.5 * 2.0  # 103.0
    setup.previous_observed_price = 99.0
    setup.last_price = 99.0
    report = _report()
    outcome = evaluate_price(setup, 110.0, "2026-01-20T15:00:00", report)
    assert outcome == "extended_before_trigger"
    assert setup.monitor_status == EXTENDED
    assert setup.terminal_reason == "EXTENDED"
    assert report.extended_before_trigger == 1


def test_missing_quote_does_not_trigger_or_invalidate():
    setup, _ = _ready_setup(ideal_entry=100.0, stop=95.0)
    setup.previous_observed_price = 99.0
    report = _report()
    outcome = evaluate_price(setup, None, "2026-01-20T15:00:00", report)
    assert outcome == "quote_failure"
    assert setup.monitor_status == READY
    assert setup.consecutive_quote_failures == 1
    assert setup.quote_stale is True
    assert report.quotes_failed == 1


def test_repeated_missing_quotes_accumulate_without_side_effects():
    setup, _ = _ready_setup(ideal_entry=100.0, stop=95.0)
    report = _report()
    evaluate_price(setup, None, "t1", report)
    evaluate_price(setup, None, "t2", report)
    evaluate_price(setup, None, "t3", report)
    assert setup.consecutive_quote_failures == 3
    assert setup.monitor_status == READY


# ---------------------------------------------------------------------
# Invalidation
# ---------------------------------------------------------------------

def test_price_at_or_below_stop_invalidates_ready_setup():
    setup, _ = _ready_setup(ideal_entry=100.0, stop=95.0)
    setup.previous_observed_price = 96.0
    report = _report()
    outcome = evaluate_price(setup, 94.5, "2026-01-20T15:00:00", report)
    assert outcome == "invalidated"
    assert setup.monitor_status == INVALIDATED
    assert setup.invalidation_price == 94.5
    assert report.invalidated == 1


def test_price_falling_through_stop_after_trigger_also_invalidates():
    setup, _ = _ready_setup(ideal_entry=100.0, stop=95.0)
    setup.previous_observed_price = 99.0
    setup.last_price = 100.0
    setup.monitor_status = TRIGGERED
    setup.trigger_price = 100.0
    report = _report()
    outcome = evaluate_price(setup, 94.0, "2026-01-20T16:00:00", report)
    assert outcome == "invalidated"
    assert setup.monitor_status == INVALIDATED


def test_eod_invalidation_reuses_scanner_consolidation_invalidated_flag():
    setup, _ = _ready_setup(ideal_entry=100.0, stop=95.0)
    setup.monitor_status = TRIGGERED
    r_today = make_scan_result(status="WATCH", consolidation_invalidated=True)
    report = _report(mode="eod")
    outcome = evaluate_eod(setup, r_today, "2026-01-21T20:45:00", report)
    assert outcome == "eod_invalidated"
    assert setup.monitor_status == INVALIDATED
    assert report.eod_rejected == 1


def test_eod_confirmed_when_scanner_status_is_breakout():
    setup, _ = _ready_setup(ideal_entry=100.0, stop=95.0)
    setup.monitor_status = TRIGGERED
    r_today = make_scan_result(status="BREAKOUT")
    report = _report(mode="eod")
    outcome = evaluate_eod(setup, r_today, "2026-01-21T20:45:00", report)
    assert outcome == "eod_confirmed"
    assert setup.monitor_status == TRIGGERED  # final archival happens in run_monitor after required alerts are durable
    assert setup.eod_status == "EOD_CONFIRMED"
    assert report.eod_confirmed == 1


def test_eod_check_runs_at_most_once_per_day():
    setup, _ = _ready_setup(ideal_entry=100.0, stop=95.0)
    setup.monitor_status = TRIGGERED
    r_today = make_scan_result(status="BREAKOUT")
    report = _report(mode="eod")
    evaluate_eod(setup, r_today, "2026-01-21T20:45:00", report)
    outcome_again = evaluate_eod(setup, r_today, "2026-01-21T20:50:00", report)
    assert outcome_again == "already_checked_today"
    assert report.eod_confirmed == 1  # not incremented twice


# ---------------------------------------------------------------------
# Duplicate-run / idempotency tests (section 28 "Duplicate tests")
# ---------------------------------------------------------------------

def test_running_evaluate_price_again_after_trigger_does_not_retrigger():
    setup, _ = _ready_setup(ideal_entry=100.0, stop=95.0)
    setup.previous_observed_price = 99.0
    setup.last_price = 99.0
    report = _report()
    outcome1 = evaluate_price(setup, 101.0, "t1", report)
    assert outcome1 == "triggered"
    assert report.triggers == 1

    outcome2 = evaluate_price(setup, 101.5, "t2", report)
    assert outcome2 == "no_change"
    assert report.triggers == 1  # still exactly one trigger recorded, not two


def test_archive_is_idempotent(tmp_path):
    from watchlist_monitor.state_store import StateStore
    store = StateStore(str(tmp_path))

    setup, _ = _ready_setup(ideal_entry=100.0, stop=95.0)
    setup.monitor_status = EXPIRED
    setup.terminal_reason = "EXPIRED"

    wrote_first = store.archive(setup, dry_run=False)
    wrote_second = store.archive(setup, dry_run=False)
    assert wrote_first is True
    assert wrote_second is False, "archiving the same setup_id twice must be a no-op"

    rows = store.read_archive()
    assert len(rows) == 1


# ---------------------------------------------------------------------
# Expiration
# ---------------------------------------------------------------------

def test_expiration_after_max_ready_trading_days():
    setup, r = _ready_setup(ideal_entry=100.0, stop=95.0,
                             as_of="2026-02-20", consolidation_start="2026-01-10")
    setup.first_seen_ready_trading_day = "2026-01-20"
    cfg = MonitorConfig()
    cfg.max_ready_trading_days = 5
    report = _report()
    outcome = evaluate_expiration(setup, r["daily_df"], dt.date(2026, 2, 20), cfg, report)
    assert outcome == "expired"
    assert setup.monitor_status == EXPIRED
    assert report.expired == 1


def test_not_yet_expired_before_threshold():
    setup, r = _ready_setup(ideal_entry=100.0, stop=95.0, as_of="2026-01-22")
    setup.first_seen_ready_trading_day = "2026-01-20"
    cfg = MonitorConfig()
    cfg.max_ready_trading_days = 20
    report = _report()
    outcome = evaluate_expiration(setup, r["daily_df"], dt.date(2026, 1, 22), cfg, report)
    assert outcome == "not_yet"
    assert setup.monitor_status == READY


# ---------------------------------------------------------------------
# refresh_scanner_fields / by_setup_id
# ---------------------------------------------------------------------

def test_refresh_scanner_fields_updates_ideal_entry_and_stop_without_recomputing_status():
    setup, r = _ready_setup(ideal_entry=100.0, stop=95.0)
    active = {setup.setup_id: setup}
    r2 = dict(r)
    r2["ideal_entry"] = 102.0
    r2["stop"] = 96.5
    r2["setup_score"] = 93.0
    refresh_scanner_fields(active, [r2], "v1", MonitorConfig(), FakeScannerConfig())
    assert setup.ideal_entry == 102.0
    assert setup.stop == 96.5
    assert setup.setup_score == 93.0
    assert setup.monitor_status == READY  # refresh never touches the lifecycle state


def test_by_setup_id_finds_tracked_setup_under_a_new_daily_status():
    r_ready = make_scan_result(status="READY")
    setup_id, _ = make_setup_id(r_ready["ticker"], r_ready)
    r_breakout = make_scan_result(status="BREAKOUT")  # same ticker/first_leg_date -> same setup_id
    mapping = by_setup_id([r_breakout], "v1")
    assert setup_id in mapping
    assert mapping[setup_id]["status"] == "BREAKOUT"


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
