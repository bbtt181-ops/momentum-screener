"""
Relative Strength vs a benchmark (SPY by default), added 30.12.2026.

For each period (3 / 6 / 12 months = 63 / 126 / 252 sessions) the stock's
return is compared with the benchmark's return over the same dates:

    RS = (1 + stock return) / (1 + benchmark return) - 1

The RS component score (0-100) maps a weighted blend of the three periods
(40% 3M, 30% 6M, 30% 12M; missing periods are dropped and the rest
re-weighted) linearly: 0% -> 50, +20% or more -> 100, -20% or less -> 0.
"""

from __future__ import annotations

import datetime as dt

import numpy as np
import pandas as pd

PERIODS = {"3m": 63, "6m": 126, "12m": 252}
BLEND = {"3m": 0.4, "6m": 0.3, "12m": 0.3}
SCORE_SPAN = 0.20          # +/-20% relative return maps to 100 / 0

_BENCH: dict = {"close": None, "symbol": None, "error": None}


def set_benchmark(cfg, as_of: dt.date | None = None) -> None:
    """Loads the benchmark's daily closes once per scan (falls back to no RS on failure)."""
    symbol = getattr(cfg, "rs_benchmark_symbol", "SPY")
    try:
        if cfg.data_provider == "eodhd":
            from data import provider_eodhd
            df = provider_eodhd.fetch_ohlcv(symbol, cfg, years=max(2, cfg.daily_history_years), interval="1d", as_of=as_of)
        else:
            from data import provider_yfinance
            df = provider_yfinance.fetch_ohlcv(symbol, years=max(2, cfg.daily_history_years), interval="1d", as_of=as_of)
        close = df["Close"].astype(float).dropna() if df is not None and len(df) else None
        _BENCH.update(close=close if close is not None and len(close) > 60 else None, symbol=symbol,
                      error=None if close is not None and len(close) > 60 else "no benchmark data")
    except Exception as e:  # noqa: BLE001 - RS is skipped, the rest of the scan goes on
        _BENCH.update(close=None, symbol=symbol, error=f"{type(e).__name__}: {e}")


def benchmark_close() -> pd.Series | None:
    return _BENCH["close"]


def relative_strength(daily: pd.DataFrame, benchmark: pd.Series | None = None) -> dict:
    """Returns {"rs_3m", "rs_6m", "rs_12m"} as percentages (or None) and "score" (0-100 or None)."""
    bench = benchmark if benchmark is not None else _BENCH["close"]
    out = {f"rs_{k}": None for k in PERIODS}
    out["score"] = None
    if bench is None or daily is None or len(daily) < PERIODS["3m"] + 1:
        return out
    close = daily["Close"].astype(float)
    b = bench.copy()
    b.index = pd.to_datetime(b.index).tz_localize(None) if getattr(b.index, "tz", None) else pd.to_datetime(b.index)
    idx = pd.to_datetime(close.index)
    if getattr(idx, "tz", None):
        idx = idx.tz_localize(None)
    end_date = idx[-1]
    b_end = b.asof(end_date)
    blend, weight = 0.0, 0.0
    for key, n in PERIODS.items():
        if len(close) <= n:
            continue
        start_date = idx[-1 - n]
        b_start = b.asof(start_date)
        if not np.isfinite(b_start) or not np.isfinite(b_end) or b_start <= 0 or close.iloc[-1 - n] <= 0:
            continue
        stock_ret = close.iloc[-1] / close.iloc[-1 - n] - 1
        bench_ret = b_end / b_start - 1
        rs = (1 + stock_ret) / (1 + bench_ret) - 1
        out[f"rs_{key}"] = round(float(rs) * 100, 1)
        blend += BLEND[key] * rs
        weight += BLEND[key]
    if weight > 0:
        blend /= weight
        out["score"] = round(float(np.clip(50 + blend / SCORE_SPAN * 50, 0, 100)), 1)
    return out
