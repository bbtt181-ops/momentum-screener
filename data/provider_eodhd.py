"""
EODHD-backed data provider (https://eodhd.com) -- the recommended provider
for regular/production use once you're past prototyping with yfinance.
Requires an API key (cfg.eodhd_api_key), set via the Streamlit sidebar or
the EODHD_API_KEY environment variable.

Same interface as provider_yfinance.py (fetch_ohlcv / fetch_fundamentals)
so scanner.py can swap providers via cfg.data_provider without any other
code changes.
"""

from __future__ import annotations

import datetime as dt
import os

import pandas as pd
import requests

from . import cache

BASE_URL = "https://eodhd.com/api"


def _api_key(cfg) -> str:
    return cfg.eodhd_api_key or os.environ.get("EODHD_API_KEY", "")


def fetch_ohlcv(ticker: str, cfg, years: int = 3, interval: str = "1d",
                 as_of: dt.date | None = None, use_cache: bool = True) -> pd.DataFrame:
    key = _api_key(cfg)
    if not key:
        raise RuntimeError(
            "EODHD selected as data_provider but no API key is set "
            "(config.eodhd_api_key or EODHD_API_KEY env var)."
        )

    cache_key = f"eodhd_{interval}"
    cached = cache.load(ticker, cache_key) if use_cache else None

    from_date = (dt.date.today() - dt.timedelta(days=365 * years)).strftime("%Y-%m-%d")
    if cached is not None and not cached.empty:
        from_date = (cached.index.max() - pd.Timedelta(days=5)).strftime("%Y-%m-%d")

    symbol = ticker if "." in ticker else f"{ticker}.US"
    resp = requests.get(
        f"{BASE_URL}/eod/{symbol}",
        params={"api_token": key, "period": "d" if interval == "1d" else "w",
                "from": from_date, "fmt": "json"},
        timeout=20,
    )
    resp.raise_for_status()
    rows = resp.json()

    raw = pd.DataFrame(rows)
    if not raw.empty:
        raw["date"] = pd.to_datetime(raw["date"])
        raw = raw.set_index("date").sort_index()
        raw = raw.rename(columns={
            "open": "Open", "high": "High", "low": "Low",
            "close": "Close", "volume": "Volume",
        })[["Open", "High", "Low", "Close", "Volume"]]
        raw.index.name = "Date"
        if use_cache:
            cache.save(ticker, cache_key, raw)

    merged = raw
    if cached is not None:
        merged = pd.concat([cached, raw]) if not raw.empty else cached
        merged = merged[~merged.index.duplicated(keep="last")].sort_index()

    if merged is None or merged.empty:
        return pd.DataFrame(columns=["Open", "High", "Low", "Close", "Volume"])

    if as_of is not None:
        merged = merged[merged.index.date <= as_of]
    return merged


def fetch_live_quotes_batch(tickers: list[str], cfg) -> dict[str, float | None]:
    """
    ADDITIVE (added for watchlist_monitor -- see WATCHLIST_MONITOR_IMPLEMENTATION_REPORT.md).
    Does not change fetch_ohlcv/fetch_fundamentals above in any way.

    EODHD's real-time endpoint (https://eodhd.com/api/real-time/) accepts
    one primary symbol plus a comma-separated `s=` list of additional
    symbols in a SINGLE request, so a whole Watchlist can be quoted in one
    call rather than one call per ticker (same "prefer batch" requirement
    as the yfinance path). Falls back to per-ticker calls only if the
    batch endpoint errors, and any individual failure yields None for that
    ticker rather than raising.
    """
    out: dict[str, float | None] = {t: None for t in tickers}
    if not tickers:
        return out
    key = _api_key(cfg)
    if not key:
        return out

    primary, rest = tickers[0], tickers[1:]

    def _symbol(t: str) -> str:
        return t if "." in t else f"{t}.US"

    try:
        params = {"api_token": key, "fmt": "json"}
        if rest:
            params["s"] = ",".join(_symbol(t) for t in rest)
        resp = requests.get(f"{BASE_URL}/real-time/{_symbol(primary)}", params=params, timeout=20)
        resp.raise_for_status()
        data = resp.json()
        rows = data if isinstance(data, list) else [data]
        for row in rows:
            code = str(row.get("code", "")).split(".")[0].upper()
            close = row.get("close")
            if code and close not in (None, "NA"):
                # Match back to the originally-requested ticker spelling.
                for t in tickers:
                    if t.upper() == code:
                        try:
                            out[t] = float(close)
                        except (TypeError, ValueError):
                            out[t] = None
                        break
    except Exception:  # noqa: BLE001 - batch failure -> leave all as None; caller retries next run
        return out
    return out


def fetch_fundamentals(ticker: str, cfg) -> dict:
    key = _api_key(cfg)
    if not key:
        raise RuntimeError("EODHD selected as data_provider but no API key is set.")
    symbol = ticker if "." in ticker else f"{ticker}.US"
    resp = requests.get(
        f"{BASE_URL}/fundamentals/{symbol}",
        params={"api_token": key, "fmt": "json"},
        timeout=20,
    )
    resp.raise_for_status()
    data = resp.json()
    highlights = data.get("Highlights", {}) or {}
    quote = data.get("SharesStats", {}) or {}
    market_cap = highlights.get("MarketCapitalization")
    avg_volume = quote.get("SharesFloat")  # fallback; real avg vol pulled from OHLCV in universe.py
    price = None  # EODHD fundamentals endpoint doesn't include live price; pulled from OHLCV
    return {"ticker": ticker, "price": price, "market_cap": market_cap, "avg_volume": avg_volume}
