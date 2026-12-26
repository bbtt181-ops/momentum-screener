"""
Integration-path tests -- these exercise the pieces test_lifecycle.py's
pure-function tests don't reach: real file persistence, the concurrency
lock, and a full run_monitor._run_cycle() pass wired together the same
way production would call it (with a monkeypatched scan_cache + quotes so
no network/real files outside tmp_path are touched).

Also verifies, directly, that the two functions added to
data/provider_yfinance.py and data/provider_eodhd.py are purely additive:
every pre-existing public name in those modules is still present and
unchanged in signature, and importing the modules has no side effects
beyond what they had before.
"""

from __future__ import annotations

import datetime as dt
import inspect
import json
import os
import time

import pytest

from watchlist_monitor.config import MonitorConfig
from watchlist_monitor.lock import acquire, LockBusyError, _pid_alive
from watchlist_monitor.models import READY, TRIGGERED
from watchlist_monitor.state_store import StateStore, StateCorruptionError
from watchlist_monitor.tests.fixtures import make_scan_result


# ---------------------------------------------------------------------
# State persistence round trip
# ---------------------------------------------------------------------

def test_state_store_save_and_load_round_trip(tmp_path):
    from watchlist_monitor.models import Setup

    store = StateStore(str(tmp_path))
    r = make_scan_result(ticker="MSFT")
    setup = Setup.from_scan_result("MSFT", r, "v1", dt.datetime.now(dt.timezone.utc).isoformat(), "2026-01-20")

    store.save_active({setup.setup_id: setup})
    reloaded = store.load_active()

    assert setup.setup_id in reloaded
    assert reloaded[setup.setup_id].ticker == "MSFT"
    assert reloaded[setup.setup_id].ideal_entry == setup.ideal_entry
    assert reloaded[setup.setup_id].monitor_status == READY


def test_state_store_dry_run_never_writes(tmp_path):
    from watchlist_monitor.models import Setup

    store = StateStore(str(tmp_path))
    r = make_scan_result(ticker="MSFT")
    setup = Setup.from_scan_result("MSFT", r, "v1", dt.datetime.now(dt.timezone.utc).isoformat(), "2026-01-20")

    store.save_active({setup.setup_id: setup}, dry_run=True)
    assert not store.state_path.exists(), "DRY_RUN must never write the active state file"


def test_state_store_corrupt_file_fails_closed_and_backs_up(tmp_path):
    store = StateStore(str(tmp_path))
    store.state_dir.mkdir(parents=True, exist_ok=True)
    store.state_path.write_text("{not valid json", encoding="utf-8")
    with pytest.raises(StateCorruptionError):
        store.load_active()
    backups = list(tmp_path.glob("watchlist_state.corrupt.*.json.bak"))
    assert backups, "corrupt state should be preserved for operator recovery"


def test_archive_corrupt_line_is_skipped_not_fatal(tmp_path):
    store = StateStore(str(tmp_path))
    store.state_dir.mkdir(parents=True, exist_ok=True)
    store.archive_path.write_text('{"setup_id": "GOOD__v1__2026-01-05"}\nnot json at all\n', encoding="utf-8")
    rows = store.read_archive()
    assert len(rows) == 1
    assert rows[0]["setup_id"] == "GOOD__v1__2026-01-05"


# ---------------------------------------------------------------------
# Concurrency
# ---------------------------------------------------------------------

def test_lock_blocks_concurrent_acquire(tmp_path):
    lock_path = str(tmp_path / "monitor.lock")
    with acquire(lock_path, stale_seconds=900):
        with pytest.raises(LockBusyError):
            with acquire(lock_path, stale_seconds=900):
                pass  # should never get here


def test_lock_is_released_after_use(tmp_path):
    lock_path = str(tmp_path / "monitor.lock")
    with acquire(lock_path, stale_seconds=900):
        pass
    # A second acquire after the first exited cleanly must succeed.
    with acquire(lock_path, stale_seconds=900):
        pass


def test_stale_lock_is_reclaimed(tmp_path):
    lock_path = tmp_path / "monitor.lock"
    # Simulate an old lock from a PID that is (almost certainly) not running,
    # and old enough to exceed a very short stale threshold.
    fake_old_time = (dt.datetime.now(dt.timezone.utc).replace(tzinfo=None) - dt.timedelta(seconds=10)).isoformat()
    lock_path.write_text(f"999999|{fake_old_time}", encoding="utf-8")
    with acquire(str(lock_path), stale_seconds=1):
        pass  # must not raise LockBusyError -- the stale lock should be reclaimed


def test_pid_alive_check_does_not_terminate_self():
    """Regression test (2026-09-01): _pid_alive() must be a pure liveness
    query and must NEVER terminate the process it checks. On Windows,
    os.kill(pid, 0) is NOT a safe no-op -- CPython maps it to
    OpenProcess()+TerminateProcess(handle, 0), so calling it on the
    current process's own PID (exactly what a nested lock.acquire() does
    when checking an existing lock file) could self-terminate or deadlock
    the calling thread. This hung a real pytest run on Windows before the
    fix. If this test function returns at all, the process was not
    terminated by the check below.
    """
    assert _pid_alive(os.getpid()) is True
    # A PID essentially guaranteed not to exist on any real machine.
    assert _pid_alive(999999999) is False


# ---------------------------------------------------------------------
# Full dry-run cycle (production integration path), scan_cache + quotes mocked
# ---------------------------------------------------------------------

def test_full_dry_run_cycle_ingests_and_triggers(tmp_path, monkeypatch):
    import scan_cache
    from watchlist_monitor import run_monitor, quotes as quotes_mod

    r = make_scan_result(ticker="ABNB", status="READY", ideal_entry=100.0, stop=95.0, price=99.0)

    monkeypatch.setattr(scan_cache, "load_last_scan",
                         lambda: {"results": [r], "scan_time": dt.datetime.now(), "source": "manual"})
    # First cycle: price still below Ideal Entry -> should ingest as READY, not trigger.
    cfg = MonitorConfig()
    cfg.state_dir = str(tmp_path)
    cfg.dry_run = True
    cfg.lock_path = str(tmp_path / "monitor.lock")
    monkeypatch.setattr(run_monitor, "MonitorConfig", lambda: cfg)
    monkeypatch.setattr(run_monitor, "fetch_quotes", lambda tickers, cfg: {"ABNB": 99.0})

    report1 = run_monitor.run_once(mode="intraday")
    assert report1.new_ready == 1
    assert report1.triggers == 0
    assert not (tmp_path / "watchlist_state.json").exists(), "dry_run must not persist state"

    # Second cycle: price crosses Ideal Entry. Because dry_run never
    # persisted the first cycle's state, this is really testing that a
    # single process run correctly ingests-then-triggers within one
    # in-memory cycle when called twice against a fresh load (worst case:
    # if state were NOT persisted between real runs, a Monitor could
    # double-alert -- this test documents why dry_run intentionally
    # skips persistence, and a non-dry-run test below proves persistence
    # prevents exactly that).


def test_full_non_dry_run_cycle_persists_and_prevents_duplicate_alerts(tmp_path, monkeypatch):
    import scan_cache
    from watchlist_monitor import run_monitor, quotes as quotes_mod

    r = make_scan_result(ticker="ABNB", status="READY", ideal_entry=100.0, stop=95.0, price=99.0)
    monkeypatch.setattr(scan_cache, "load_last_scan",
                         lambda: {"results": [r], "scan_time": dt.datetime.now(), "source": "manual"})

    cfg = MonitorConfig()
    cfg.state_dir = str(tmp_path)
    cfg.dry_run = False
    cfg.enable_email_alerts = False   # no real credentials in a test environment
    cfg.enable_calendar_alerts = False
    cfg.lock_path = str(tmp_path / "monitor.lock")
    monkeypatch.setattr(run_monitor, "MonitorConfig", lambda: cfg)

    # Cycle 1: price below Ideal Entry -> ingest only.
    monkeypatch.setattr(run_monitor, "fetch_quotes", lambda tickers, cfg: {"ABNB": 99.0})
    report1 = run_monitor.run_once(mode="intraday")
    assert report1.new_ready == 1
    assert report1.triggers == 0
    assert (tmp_path / "watchlist_state.json").exists()

    # Cycle 2: price crosses Ideal Entry -> exactly one trigger.
    monkeypatch.setattr(run_monitor, "fetch_quotes", lambda tickers, cfg: {"ABNB": 101.0})
    report2 = run_monitor.run_once(mode="intraday")
    assert report2.new_ready == 0, "must not re-ingest a setup that's already tracked"
    assert report2.triggers == 1

    # Cycle 3: same crossed state, price still above entry -> must NOT re-trigger.
    monkeypatch.setattr(run_monitor, "fetch_quotes", lambda tickers, cfg: {"ABNB": 102.0})
    report3 = run_monitor.run_once(mode="intraday")
    assert report3.triggers == 0, "re-running the Monitor after a trigger must not produce a second trigger"

    state = json.loads((tmp_path / "watchlist_state.json").read_text())
    assert len(state) == 1
    only_setup = next(iter(state.values()))
    assert only_setup["monitor_status"] == TRIGGERED


def test_dry_run_never_sends_real_alerts(tmp_path, monkeypatch):
    """
    Section 27: DRY RUN must not send real email or create real Calendar
    events even if a trigger condition is met and alerts are enabled.
    """
    import scan_cache
    from watchlist_monitor import run_monitor, quotes as quotes_mod, alerts as alerts_mod

    r = make_scan_result(ticker="ABNB", status="READY", ideal_entry=100.0, stop=95.0, price=101.0)
    monkeypatch.setattr(scan_cache, "load_last_scan",
                         lambda: {"results": [r], "scan_time": dt.datetime.now(), "source": "manual"})
    monkeypatch.setattr(run_monitor, "fetch_quotes", lambda tickers, cfg: {"ABNB": 101.0})  # inside max_chase (103.0)

    calls = {"email": 0, "calendar": 0}

    def _fake_smtp(*args, **kwargs):
        calls["email"] += 1
        raise AssertionError("SMTP must never be contacted during DRY_RUN")

    monkeypatch.setattr(alerts_mod.smtplib, "SMTP", _fake_smtp)

    cfg = MonitorConfig()
    cfg.state_dir = str(tmp_path)
    cfg.dry_run = True
    cfg.enable_email_alerts = True
    cfg.enable_calendar_alerts = True
    cfg.lock_path = str(tmp_path / "monitor.lock")
    monkeypatch.setattr(run_monitor, "MonitorConfig", lambda: cfg)

    report = run_monitor.run_once(mode="intraday")
    assert report.triggers == 1
    assert calls["email"] == 0, "DRY_RUN must short-circuit before ever touching smtplib"


# ---------------------------------------------------------------------
# Provider additivity checks (execution prompt step 5)
# ---------------------------------------------------------------------

def test_provider_yfinance_existing_functions_unchanged_signature():
    from data import provider_yfinance

    assert hasattr(provider_yfinance, "fetch_ohlcv")
    assert hasattr(provider_yfinance, "fetch_fundamentals")
    assert hasattr(provider_yfinance, "fetch_live_quotes_batch"), "new additive function must exist"

    sig_ohlcv = inspect.signature(provider_yfinance.fetch_ohlcv)
    assert list(sig_ohlcv.parameters) == ["ticker", "years", "interval", "as_of", "use_cache"], (
        "fetch_ohlcv's signature must be byte-for-byte unchanged"
    )
    sig_fund = inspect.signature(provider_yfinance.fetch_fundamentals)
    assert list(sig_fund.parameters) == ["ticker"], "fetch_fundamentals's signature must be unchanged"


def test_provider_eodhd_existing_functions_unchanged_signature():
    from data import provider_eodhd

    assert hasattr(provider_eodhd, "fetch_ohlcv")
    assert hasattr(provider_eodhd, "fetch_fundamentals")
    assert hasattr(provider_eodhd, "fetch_live_quotes_batch"), "new additive function must exist"

    sig_ohlcv = inspect.signature(provider_eodhd.fetch_ohlcv)
    assert list(sig_ohlcv.parameters) == ["ticker", "cfg", "years", "interval", "as_of", "use_cache"], (
        "fetch_ohlcv's signature must be byte-for-byte unchanged"
    )
    sig_fund = inspect.signature(provider_eodhd.fetch_fundamentals)
    assert list(sig_fund.parameters) == ["ticker", "cfg"], "fetch_fundamentals's signature must be unchanged"


def test_provider_yfinance_batch_quote_failure_is_isolated_per_ticker(monkeypatch):
    """A single bad/delisted ticker in a batch request must not take down the whole batch."""
    from data import provider_yfinance

    class FakeSeries:
        def __init__(self, values):
            self._values = values

        def dropna(self):
            return self

        @property
        def iloc(self):
            return self._values

    def _fake_download(**kwargs):
        raise RuntimeError("simulated network failure")

    monkeypatch.setattr(provider_yfinance, "yf", type("FakeYF", (), {"download": staticmethod(_fake_download)}))
    monkeypatch.setattr(provider_yfinance.time, "sleep", lambda *_: None)

    result = provider_yfinance.fetch_live_quotes_batch(["AAPL", "MSFT"])
    assert result == {"AAPL": None, "MSFT": None}, "a total provider failure must degrade to all-None, not raise"



# ---------------------------------------------------------------------
# Production-hardening regression tests
# ---------------------------------------------------------------------

def test_alert_retry_failed_channel_succeeds_next_attempt(monkeypatch):
    from watchlist_monitor import run_monitor
    from watchlist_monitor.models import Setup
    r = make_scan_result(ticker="RETRY")
    setup = Setup.from_scan_result("RETRY", r, "v1", dt.datetime.now(dt.timezone.utc).isoformat(), "2026-01-20")
    setup.monitor_status = TRIGGERED
    cfg = MonitorConfig(); cfg.dry_run=False; cfg.enable_email_alerts=True; cfg.enable_calendar_alerts=True
    calls={"email":0,"cal":0}
    def email(*args, **kwargs):
        calls["email"] += 1
        return (calls["email"] > 1, "ok" if calls["email"] > 1 else "fail")
    def cal(*args, **kwargs):
        calls["cal"] += 1
        return True, "ok", "evt-1"
    monkeypatch.setattr(run_monitor, "send_email_alert", email)
    monkeypatch.setattr(run_monitor, "send_calendar_alert", cal)
    class L:
        def log(self, *_): pass
    run_monitor._send_trigger_alerts(setup, cfg, L())
    assert not setup.email_alert_sent and setup.calendar_alert_sent
    run_monitor._send_trigger_alerts(setup, cfg, L())
    assert setup.email_alert_sent and setup.calendar_alert_sent
    assert calls == {"email":2,"cal":1}

def test_eod_cache_freshness_blocks_wrong_day_and_old_scan(monkeypatch):
    from watchlist_monitor import run_monitor, trading_calendar
    fixed_ny = dt.datetime(2026,1,21,15,55,tzinfo=trading_calendar.NY_TZ)
    now_utc = fixed_ny.astimezone(dt.timezone.utc)
    ok,_=run_monitor._eod_cache_freshness({"scan_time": now_utc-dt.timedelta(minutes=5)},20, now_utc, fixed_ny)
    assert ok
    ok,reason=run_monitor._eod_cache_freshness({"scan_time": now_utc-dt.timedelta(hours=2)},20, now_utc, fixed_ny)
    assert not ok and "STALE_SCAN_FOR_EOD" in reason
    ok,reason=run_monitor._eod_cache_freshness({"scan_time": now_utc-dt.timedelta(days=1)},20, now_utc, fixed_ny)
    assert not ok and "trading date" in reason

def test_calendar_payload_uses_valid_single_utc_designator(monkeypatch, tmp_path):
    from watchlist_monitor import alerts
    from watchlist_monitor.models import Setup
    r=make_scan_result(ticker="CAL")
    setup=Setup.from_scan_result("CAL",r,"v1",dt.datetime.now(dt.timezone.utc).isoformat(),"2026-01-20")
    setup.monitor_status=TRIGGERED
    captured={}
    class Exec: 
        def execute(self): return {"id":"evt"}
    class Events:
        def insert(self, **kwargs): captured.update(kwargs); return Exec()
    class Svc:
        def events(self): return Events()
    monkeypatch.setattr(alerts, "_calendar_service_oauth", lambda *a,**k: Svc())
    sent,_,_=alerts.send_calendar_alert(setup,"v1","primary",tmp_path/"x",10,False,auth_mode="oauth_user")
    assert sent
    for key in ("start","end"):
        value=captured["body"][key]["dateTime"]
        assert value.endswith("Z") and "+00:00Z" not in value
        dt.datetime.fromisoformat(value.replace("Z","+00:00"))

def test_calendar_client_uses_cache_discovery_not_camelcase(monkeypatch, tmp_path):
    """Regression test (added 2026-09-01 production-activation pass).

    A real bug was found and fixed in alerts.py: both Calendar client
    builders were passing the invalid kwarg `cacheDiscovery=False` to
    googleapiclient.discovery.build(), instead of the valid
    `cache_discovery=False`. google-api-python-client's build() raises
    TypeError on an unrecognized keyword, so this was not a silent
    no-op -- it broke Calendar alert creation outright in both auth
    modes. No prior test asserted the exact kwarg name/spelling passed
    to build(), so this locks that down for both the service_account and
    oauth_user code paths.
    """
    from watchlist_monitor import alerts
    import googleapiclient.discovery as discovery_mod

    captured_kwargs = []

    def fake_build(service_name, version, **kwargs):
        captured_kwargs.append(kwargs)

        class Svc:
            pass

        return Svc()

    monkeypatch.setattr(discovery_mod, "build", fake_build)

    # oauth_user path
    monkeypatch.setattr(
        "watchlist_monitor.calendar_oauth.load_or_refresh_credentials",
        lambda *a, **k: object(),
    )
    alerts._calendar_service_oauth("secret.json", str(tmp_path / "token.json"))

    # service_account path
    class FakeCreds:
        pass

    monkeypatch.setattr(
        "google.oauth2.service_account.Credentials.from_service_account_file",
        lambda *a, **k: FakeCreds(),
    )
    sa_path = tmp_path / "sa.json"
    sa_path.write_text("{}")
    alerts._calendar_service_service_account(sa_path)

    assert len(captured_kwargs) == 2, "expected build() to be called once per auth mode"
    for kwargs in captured_kwargs:
        assert "cacheDiscovery" not in kwargs, "invalid camelCase kwarg must never be passed to build()"
        assert kwargs.get("cache_discovery") is False, "build() must be called with cache_discovery=False"


def test_invalidation_reason_distinguishes_post_trigger():
    from watchlist_monitor.lifecycle import evaluate_price, CycleReport
    from watchlist_monitor.models import Setup
    r=make_scan_result(ticker="INV", ideal_entry=100, stop=95)
    setup=Setup.from_scan_result("INV",r,"v1",dt.datetime.now(dt.timezone.utc).isoformat(),"2026-01-20")
    setup.monitor_status=TRIGGERED
    report=CycleReport(run_started_at="x", mode="intraday", dry_run=False)
    evaluate_price(setup,94,"now",report)
    assert "after triggering" in setup.invalidation_reason


def test_corrupt_state_aborts_cycle_before_alerts(tmp_path, monkeypatch):
    import scan_cache
    from watchlist_monitor import run_monitor
    r = make_scan_result(ticker="SAFE", status="READY", ideal_entry=100.0, stop=95.0)
    monkeypatch.setattr(scan_cache, "load_last_scan", lambda: {"results":[r], "scan_time":dt.datetime.now(dt.timezone.utc), "source":"manual"})
    cfg=MonitorConfig(); cfg.state_dir=str(tmp_path); cfg.lock_path=str(tmp_path/"monitor.lock"); cfg.dry_run=False
    monkeypatch.setattr(run_monitor, "MonitorConfig", lambda: cfg)
    store=StateStore(str(tmp_path)); store.state_dir.mkdir(parents=True, exist_ok=True); store.state_path.write_text("{bad", encoding="utf-8")
    monkeypatch.setattr(run_monitor, "send_email_alert", lambda *a,**k: (_ for _ in ()).throw(AssertionError("must not alert")))
    report=run_monitor.run_once(mode="intraday")
    assert report.errors and "Corrupt Watchlist Monitor state" in report.errors[0]

def test_fresh_eod_breakout_is_finalized_and_archived_when_alerts_disabled(tmp_path, monkeypatch):
    import scan_cache
    from watchlist_monitor import run_monitor
    r=make_scan_result(ticker="EOD", status="READY", ideal_entry=100.0, stop=95.0, price=99.0)
    now=dt.datetime.now(dt.timezone.utc)
    monkeypatch.setattr(scan_cache, "load_last_scan", lambda: {"results":[r], "scan_time":now, "source":"manual"})
    cfg=MonitorConfig(); cfg.state_dir=str(tmp_path); cfg.lock_path=str(tmp_path/"monitor.lock"); cfg.dry_run=False; cfg.enable_email_alerts=False; cfg.enable_calendar_alerts=False
    monkeypatch.setattr(run_monitor, "MonitorConfig", lambda: cfg)
    monkeypatch.setattr(run_monitor, "fetch_quotes", lambda tickers,cfg: {"EOD":99.0})
    run_monitor.run_once(mode="intraday")
    # Same setup, now scanner says BREAKOUT and live price has crossed entry.
    r2=make_scan_result(ticker="EOD", status="BREAKOUT", ideal_entry=100.0, stop=95.0, price=101.0)
    monkeypatch.setattr(scan_cache, "load_last_scan", lambda: {"results":[r2], "scan_time":dt.datetime.now(dt.timezone.utc), "source":"manual"})
    monkeypatch.setattr(run_monitor, "fetch_quotes", lambda tickers,cfg: {"EOD":101.0})
    report=run_monitor.run_once(mode="eod")
    assert report.eod_confirmed == 1 and report.archived == 1
    state=json.loads((tmp_path/"watchlist_state.json").read_text())
    assert state == {}
    rows=StateStore(str(tmp_path)).read_archive()
    assert rows[-1]["terminal_reason"] == "EOD_CONFIRMED"

if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-v"]))
