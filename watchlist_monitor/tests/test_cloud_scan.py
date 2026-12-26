"""Cloud scan hand-off: monitor_export.py (runs in the workflow) -> cloud_scan.py (runs on the PC)."""

from __future__ import annotations

import datetime as dt
import gzip
import json

import pandas as pd

import monitor_export
from watchlist_monitor import cloud_scan, trading_calendar
from watchlist_monitor.lifecycle import by_setup_id
from watchlist_monitor.models import make_setup_id
from watchlist_monitor.tests.fixtures import make_scan_result


class _Log:
    def __init__(self):
        self.lines = []

    def log(self, msg):
        self.lines.append(msg)


def _export_to_state(tmp_path, results, scan_time):
    payload = monitor_export.build_payload({"results": results, "scan_time": scan_time, "source": "daily"})
    data = json.dumps(payload, default=monitor_export._json_default).encode("utf-8")
    (tmp_path / cloud_scan.FILE_NAME).write_bytes(gzip.compress(data))
    return cloud_scan.load(str(tmp_path))


def test_round_trip_keeps_setup_ids_and_fields(tmp_path):
    a = make_scan_result("AAA", first_leg_date="2026-01-05")
    b = make_scan_result("BBB", status="WATCH", first_leg_date="2026-01-07")
    # A pandas Timestamp first-leg date, as the real scanner produces.
    a["first_leg"]["date"] = pd.Timestamp("2026-01-05")
    loaded = _export_to_state(tmp_path, [a, b], dt.datetime(2026, 1, 20, 21, 5))

    assert loaded["source"] == "cloud"
    assert [r["ticker"] for r in loaded["results"]] == ["AAA", "BBB"]
    for orig, new in zip([a, b], loaded["results"]):
        assert make_setup_id(orig["ticker"], orig, "v1") == make_setup_id(new["ticker"], new, "v1")
        for k in ("status", "ideal_entry", "stop", "atr", "grade", "setup_score", "stop_method"):
            assert new[k] == orig[k]
        assert new["consolidation"]["invalidated"] == orig["consolidation"]["invalidated"]
    assert set(by_setup_id([a, b], "v1")) == set(by_setup_id(loaded["results"], "v1"))


def test_daily_dates_rebuild_a_usable_index(tmp_path):
    a = make_scan_result("AAA", as_of="2026-01-20", n_bars=40)
    loaded = _export_to_state(tmp_path, [a], dt.datetime(2026, 1, 20, 21, 5))
    df = loaded["results"][0]["daily_df"]
    assert len(df.index) == 40
    start, end = dt.date(2026, 1, 5), dt.date(2026, 1, 20)
    assert (trading_calendar.trading_days_between(df, start, end)
            == trading_calendar.trading_days_between(a["daily_df"], start, end))


def test_naive_scan_time_is_read_as_israel_time(tmp_path):
    loaded = _export_to_state(tmp_path, [make_scan_result()], dt.datetime(2026, 1, 20, 21, 5))
    assert loaded["scan_time"].astimezone(dt.timezone.utc) == dt.datetime(2026, 1, 20, 19, 5, tzinfo=dt.timezone.utc)


def test_pick_newer():
    utc = dt.timezone.utc
    local = {"results": [], "scan_time": None, "source": "daily"}
    cloud = {"results": [], "scan_time": dt.datetime(2026, 1, 20, 19, 5, tzinfo=utc), "source": "cloud"}
    assert cloud_scan.pick_newer(local, dt.datetime(2025, 10, 29, tzinfo=utc), cloud) is cloud
    assert cloud_scan.pick_newer(local, dt.datetime(2026, 1, 21, tzinfo=utc), cloud) is local
    assert cloud_scan.pick_newer(None, None, cloud) is cloud
    assert cloud_scan.pick_newer(local, dt.datetime(2026, 1, 21, tzinfo=utc), None) is local


def test_load_missing_or_corrupt_returns_none(tmp_path):
    assert cloud_scan.load(str(tmp_path)) is None
    (tmp_path / cloud_scan.FILE_NAME).write_bytes(b"not gzip")
    assert cloud_scan.load(str(tmp_path)) is None


def test_refresh_without_credential_is_logged_and_throttled(tmp_path, monkeypatch):
    monkeypatch.setattr(cloud_scan, "_github_token", lambda: None)
    log = _Log()
    now = dt.datetime(2026, 1, 20, 20, 0, tzinfo=dt.timezone.utc)
    cloud_scan.refresh(str(tmp_path), log, now_utc=now)
    assert any("no GitHub credential" in line for line in log.lines)
    cloud_scan.refresh(str(tmp_path), log, now_utc=now + dt.timedelta(minutes=5))
    assert len(log.lines) == 1  # second call inside the check interval does nothing


def test_refresh_never_raises(tmp_path, monkeypatch):
    monkeypatch.setattr(cloud_scan, "_github_token", lambda: "tok")
    monkeypatch.setattr(cloud_scan, "_read_meta", lambda _d: (_ for _ in ()).throw(RuntimeError("network down")))
    log = _Log()
    cloud_scan.refresh(str(tmp_path), log)
    assert any("refresh failed" in line for line in log.lines)
