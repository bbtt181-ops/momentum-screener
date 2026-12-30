"""Tests for the 30.12.2026 review fixes: grade/status rules, RS, track record, fast indicators."""

import datetime as dt
import pathlib
import sys

import numpy as np
import pandas as pd

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[1]))

from config import ScreenerConfig  # noqa: E402
from data import universe  # noqa: E402
from indicators.core import linreg_r2, linreg_slope  # noqa: E402
from scoring import benchmark, grade_rules  # noqa: E402
import track_record  # noqa: E402


def _res(grade, status, rs6=None):
    return {"ok": True, "grade": grade, "status": status, "rs": {"rs_6m": rs6}}


# ---------------------------------------------------------------- grade / status rules
def test_a_plus_requires_breakout():
    cfg = ScreenerConfig()
    assert grade_rules.apply_rules(_res("A+", "READY"), cfg)["grade"] == "A"
    assert grade_rules.apply_rules(_res("A+", "WATCH"), cfg)["grade"] == "A"
    assert grade_rules.apply_rules(_res("A+", "BREAKOUT"), cfg)["grade"] == "A+"


def test_reject_is_never_ready():
    cfg = ScreenerConfig()
    r = grade_rules.apply_rules(_res("REJECT", "READY"), cfg)
    assert r["status"] == "REJECTED"
    assert grade_rules.apply_rules(_res("REJECT", "WATCH"), cfg)["status"] == "REJECTED"
    assert grade_rules.apply_rules(_res("B", "READY"), cfg)["status"] == "READY"


def test_rs_hard_filter_off_by_default_and_on_rejects():
    cfg = ScreenerConfig()
    assert cfg.rs_hard_filter is False
    assert grade_rules.apply_rules(_res("A", "READY", rs6=-3.0), cfg)["grade"] == "A"
    cfg.rs_hard_filter = True
    r = grade_rules.apply_rules(_res("A", "READY", rs6=-3.0), cfg)
    assert r["grade"] == "REJECT" and r["status"] == "REJECTED"
    assert grade_rules.apply_rules(_res("A", "READY", rs6=4.0), cfg)["grade"] == "A"


def test_weights_still_sum_to_100():
    assert abs(sum(ScreenerConfig().setup_score_weights.values()) - 100) < 1e-9


# ---------------------------------------------------------------- relative strength
def _series(values, start="2025-01-01"):
    idx = pd.bdate_range(start, periods=len(values))
    return pd.Series(values, index=idx, dtype=float)


def test_rs_outperformance_and_score():
    n = 300
    bench = _series(np.linspace(100, 110, n))               # +10% over the window
    stock = pd.DataFrame({"Close": _series(np.linspace(100, 150, n))})
    rs = benchmark.relative_strength(stock, bench)
    assert rs["rs_3m"] > 0 and rs["rs_6m"] > 0 and rs["rs_12m"] > 0
    assert 50 < rs["score"] <= 100
    weak = pd.DataFrame({"Close": _series(np.linspace(100, 80, n))})
    assert benchmark.relative_strength(weak, bench)["score"] < 50


def test_rs_matches_formula():
    n = 300
    bench = _series(np.linspace(100, 120, n))
    stock = pd.DataFrame({"Close": _series(np.linspace(50, 75, n))})
    rs = benchmark.relative_strength(stock, bench)
    s, b = stock["Close"], bench
    expected = ((s.iloc[-1] / s.iloc[-1 - 63]) / (b.iloc[-1] / b.iloc[-1 - 63]) - 1) * 100
    assert abs(rs["rs_3m"] - round(expected, 1)) < 1e-9


def test_rs_none_without_benchmark(monkeypatch):
    monkeypatch.setitem(benchmark._BENCH, "close", None)
    stock = pd.DataFrame({"Close": _series(np.linspace(100, 150, 300))})
    assert benchmark.relative_strength(stock)["score"] is None


# ---------------------------------------------------------------- fast indicators = old polyfit versions
def _old_slope(series, window):
    def f(y):
        if np.any(np.isnan(y)):
            return np.nan
        x = np.arange(len(y))
        m = np.mean(y) if np.mean(y) != 0 else 1e-9
        return np.polyfit(x, y, 1)[0] / m * 100.0
    return series.rolling(window).apply(f, raw=True)


def _old_r2(series, window):
    def f(y):
        if np.any(np.isnan(y)):
            return np.nan
        x = np.arange(len(y))
        fit = np.polyval(np.polyfit(x, y, 1), x)
        tot = np.sum((y - np.mean(y)) ** 2)
        return 0.0 if tot == 0 else 1.0 - np.sum((y - fit) ** 2) / tot
    return series.rolling(window).apply(f, raw=True)


def test_vectorized_indicators_match_polyfit():
    rng = np.random.default_rng(1)
    s = _series(100 + np.cumsum(rng.normal(0, 1, 400)))
    s.iloc[50] = np.nan
    for w in (5, 10, 20):
        a, b = linreg_slope(s, w), _old_slope(s, w)
        assert np.allclose(a, b, equal_nan=True, atol=1e-9)
        a, b = linreg_r2(s, w), _old_r2(s, w)
        assert np.allclose(a, b, equal_nan=True, atol=1e-9)


# ---------------------------------------------------------------- universe
def test_normalize_share_classes():
    assert universe._normalize(["BRK.B", "aapl", "bad ticker", "GOOGL"]) == ["AAPL", "BRK-B", "GOOGL"]


def test_seed_list_has_no_dead_symbols():
    seed = set(universe.load_default_universe())
    assert not seed & {"CFLT", "EA", "FI", "GPS", "MMC", "PXD", "ROKU", "SQ", "WBA", "WBD"}
    assert {"FISV", "GAP", "MRSH", "XYZ"} <= seed


# ---------------------------------------------------------------- track record
def _hist(closes, highs=None, lows=None, start="2026-12-01"):
    idx = pd.bdate_range(start, periods=len(closes))
    c = np.array(closes, dtype=float)
    return pd.DataFrame({"Open": c, "High": highs if highs is not None else c,
                         "Low": lows if lows is not None else c, "Close": c}, index=idx)


def test_track_record_forward_returns_and_hits():
    hist = _hist([100] + [101 + i for i in range(70)])
    row = pd.Series({"scan_date": str(hist.index[0].date()), "status": "READY", "entry": 103.0, "stop": 95.0})
    out = track_record.evaluate_row(row, hist)
    assert out["ret_5d"] == round((hist["Close"].iloc[5] / 100 - 1) * 100, 2)
    assert out["ret_60d"] is not None
    assert out["entry_hit"] is True and out["stop_hit"] is False


def test_track_record_stop_after_entry():
    closes = [100, 104, 99, 94, 93]
    hist = _hist(closes)
    row = pd.Series({"scan_date": str(hist.index[0].date()), "status": "READY", "entry": 103.0, "stop": 95.0})
    out = track_record.evaluate_row(row, hist)
    assert out["entry_hit"] and out["stop_hit"] and out["ret_5d"] is None


def test_track_record_log_roundtrip(tmp_path, monkeypatch):
    monkeypatch.setattr(track_record, "LOG_PATH", tmp_path / "log.csv")
    results = [
        {"ok": True, "ticker": "AAA", "grade": "A", "status": "READY", "setup_score": 73, "price": 10,
         "ideal_entry": 10.5, "stop": 9.5, "stop_pct": 9.5, "last_bar_date": dt.date(2026, 12, 29)},
        {"ok": True, "ticker": "BBB", "grade": "C", "status": "WATCH", "setup_score": 63, "price": 10,
         "ideal_entry": 11, "stop": 9, "stop_pct": 18, "last_bar_date": dt.date(2026, 12, 29)},
        {"ok": False, "ticker": "CCC"},
    ]
    t = dt.datetime(2026, 12, 29, 21, 0)
    assert track_record.log_scan(results, t, "manual") == 1
    assert track_record.log_scan(results, t + dt.timedelta(hours=1), "manual") == 1
    log = track_record.load_log(include_remote=False)
    assert list(log["ticker"]) == ["AAA"]            # deduplicated per day, grade C not logged
