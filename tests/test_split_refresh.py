"""
Offline tests for the split/dividend re-download in data/provider_yfinance.py.
Fake downloads and a temporary cache: no network, no email, real cache untouched.
"""

import sys
from pathlib import Path

import numpy as np
import pandas as pd
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from data import cache, provider_yfinance as provider  # noqa: E402


@pytest.fixture
def yahoo(monkeypatch, tmp_path):
    """Controllable fake Yahoo. factor=0.25 simulates a 4:1 split re-adjusting all history."""
    state = {"factor": 1.0, "end": "2026-12-17", "full_ok": True, "full_calls": 0}

    def download(ticker, start=None, period=None, **kwargs):
        if period:
            state["full_calls"] += 1
            if not state["full_ok"]:
                return pd.DataFrame()
        idx = pd.bdate_range(end=state["end"], periods=800)
        close = np.linspace(50, 100, 800) * state["factor"]
        hist = pd.DataFrame({"Open": close, "High": close, "Low": close, "Close": close, "Volume": 1e6}, index=idx)
        return hist[hist.index >= pd.Timestamp(start)] if start else hist

    monkeypatch.setattr(cache, "DB_PATH", tmp_path / "test.sqlite")
    monkeypatch.setattr(provider.yf, "download", download)
    monkeypatch.setattr(provider.time, "sleep", lambda *_: None)
    monkeypatch.setattr(provider, "LAST_FETCH_FRESH", {})
    return state


def _max_move(df):
    return df["Close"].pct_change().abs().max()


def test_failed_full_redownload_does_not_mix_price_bases(yahoo):
    provider.fetch_ohlcv("AAA")
    before = cache.load("AAA", "1d")

    yahoo.update(factor=0.25, end="2026-12-18", full_ok=False)
    df = provider.fetch_ohlcv("AAA")

    assert _max_move(df) < 0.05, "old and new price bases were mixed"
    assert provider.LAST_FETCH_FRESH["AAA"] is False, "ticker must be reported as failed"
    pd.testing.assert_frame_equal(cache.load("AAA", "1d"), before)


def test_next_run_retries_and_recovers(yahoo):
    provider.fetch_ohlcv("AAA")
    yahoo.update(factor=0.25, end="2026-12-18", full_ok=False)
    provider.fetch_ohlcv("AAA")

    yahoo.update(end="2026-12-21", full_ok=True, full_calls=0)
    df = provider.fetch_ohlcv("AAA")

    assert yahoo["full_calls"] == 1, "the full re-download must be tried again"
    assert provider.LAST_FETCH_FRESH["AAA"] is True
    assert _max_move(df) < 0.05
    assert df.index[-1] == pd.Timestamp("2026-12-21")
    assert df["Close"].iloc[-1] == pytest.approx(25.0)
