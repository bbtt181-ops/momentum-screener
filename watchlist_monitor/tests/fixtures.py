from __future__ import annotations

import datetime as dt

import pandas as pd


def make_scan_result(ticker: str = "TEST", status: str = "READY", ideal_entry: float = 100.0,
                      stop: float = 95.0, atr: float = 2.0, price: float = 98.0,
                      first_leg_date: str = "2026-01-05", as_of: str = "2026-01-20",
                      consolidation_start: str = "2026-01-10", consolidation_invalidated: bool = False,
                      setup_score: float = 91.0, grade: str = "A", n_bars: int = 40) -> dict:
    """
    A minimal but shape-correct scan result dict, matching the real fields
    scanner.scan_ticker_from_df() produces (see scanner.py). Only the
    fields the Watchlist Monitor actually reads are populated with
    meaningful values; everything else is a plausible placeholder.
    """
    dates = pd.bdate_range(end=as_of, periods=n_bars)
    daily_df = pd.DataFrame({
        "Open": 90.0, "High": 91.0, "Low": 89.0, "Close": 90.0, "Volume": 1_000_000,
    }, index=dates)

    return {
        "ticker": ticker,
        "ok": True,
        "error": None,
        "as_of": dt.date.fromisoformat(as_of),
        "price": price,
        "status": status,
        "setup_score": setup_score,
        "grade": grade,
        "resistance": ideal_entry / 1.002,
        "ideal_entry": ideal_entry,
        "distance_to_entry_pct": (price - ideal_entry) / ideal_entry if ideal_entry else None,
        "extended": False,
        "stop": stop,
        "stop_pct": (ideal_entry - stop) / ideal_entry * 100 if ideal_entry else None,
        "stop_method": "Higher Low - ATR buffer",
        "risk_per_share": ideal_entry - stop,
        "stop_too_wide": False,
        "atr": atr,
        "adr": atr * 1.1,
        "first_leg": {
            "confirmed": True,
            "date": dt.date.fromisoformat(first_leg_date),
            "score": 78.0,
            "weekly_score": 70.0,
        },
        "consolidation": {
            "found": True,
            "start_date": dt.date.fromisoformat(consolidation_start),
            "end_date": dt.date.fromisoformat(as_of),
            "days": (dt.date.fromisoformat(as_of) - dt.date.fromisoformat(consolidation_start)).days,
            "min_days": 7,
            "higher_low": True,
            "higher_low_price": stop + 1.0,
            "higher_low_date": dt.date.fromisoformat(consolidation_start),
            "consolidation_low": stop + 0.5,
            "ema20_violation_days": 0,
            "invalidated": consolidation_invalidated,
            "invalidation_reason": "meaningful close below EMA20" if consolidation_invalidated else None,
            "note": None,
        },
        "daily_df": daily_df,
        "weekly_df": daily_df,
    }
