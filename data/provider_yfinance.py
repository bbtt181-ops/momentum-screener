"""
yfinance-backed data provider.

yfinance is unofficial (it scrapes Yahoo Finance) and can be rate-limited
or change shape without notice -- that's why it's the *default/prototype*
provider per the methodology doc, with EODHD recommended as the paid,
higher-reliability option for regular/production use (see
provider_eodhd.py, same interface).

No look-ahead: fetch_ohlcv never returns rows beyond `as_of` (defaults to
"today"), and the caller is responsible for only scoring rows that existed
at scan time.
"""

from __future__ import annotations

import datetime as dt
import random
import time

import pandas as pd
import yfinance as yf

from . import cache

# Yahoo throttles/blocks bursts of rapid, back-to-back requests (each ticker
# in a scan is otherwise a brand-new request in well under a second). A
# small randomized delay before each call, plus one retry with a longer
# backoff if the first attempt comes back empty, makes a 200+ ticker scan
# behave like a human clicking around rather than a bot -- this is the fix
# for scans where every single ticker fails with "insufficient history"
# even though a single one-off yf.download() call works fine.
REQUEST_DELAY_RANGE = (0.35, 0.75)
RETRY_BACKOFF_SEC = 2.5


# Stage 1 (19.12.2026): per-ticker result of the last download in this run.
# True = fresh rows came back, False = the download failed/empty and only
# cached bars were returned. Read by scanner.scan_ticker for the stale check.
LAST_FETCH_FRESH: dict[str, bool] = {}
# Adjusted closes that differ by more than this on overlapping days mean a
# split or dividend re-adjusted Yahoo's history -> re-download it in full.
READJUST_TOLERANCE = 0.005


# Batch prefetch (30.12.2026): one multi-ticker yf.download per chunk instead of
# one throttled request per ticker. Results live in memory for the rest of the
# process, keyed by the price "freshness key" (NY date, plus the hour while the
# market is open), so a second scan the same day reuses them instantly.
BATCH_CHUNK = 150
_BATCH: dict[str, pd.DataFrame] = {}
_BATCH_META: dict[str, object] = {"key": None}


def freshness_key(now: pd.Timestamp | None = None) -> str:
    """Same key = same prices. Changes every hour during the US session, once a day otherwise."""
    now = now if now is not None else pd.Timestamp.now(tz="America/New_York")
    minute = now.hour * 60 + now.minute
    if now.weekday() < 5 and 9 * 60 + 30 <= minute < 16 * 60 + 15:
        return f"{now.date()}-h{now.hour}"
    return f"{now.date()}-closed" if minute >= 16 * 60 + 15 else f"{now.date()}-pre"


def prefetch(tickers: list[str], years: int = 3, interval: str = "1d", progress_callback=None) -> dict:
    """
    Downloads daily bars for many tickers in a few batched requests. Tickers that
    come back empty are left out, and fetch_ohlcv falls back to the single-ticker
    path for them. Returns {"downloaded": n, "failed": [...], "reused": n, "seconds": s}.
    """
    key = f"{freshness_key()}|{years}|{interval}"
    if _BATCH_META["key"] != key:
        _BATCH.clear()
        _BATCH_META["key"] = key
    todo = [t for t in dict.fromkeys(tickers) if t not in _BATCH]
    started = time.time()
    failed = []
    chunks = [todo[i:i + BATCH_CHUNK] for i in range(0, len(todo), BATCH_CHUNK)]
    for n, chunk in enumerate(chunks):
        if progress_callback:
            progress_callback(n, len(chunks), chunk)
        raw = None
        for attempt in range(2):
            try:
                raw = yf.download(chunk, period=f"{years}y", interval=interval, auto_adjust=True,
                                  group_by="ticker", threads=True, progress=False)
                break
            except Exception:  # noqa: BLE001 - retry once, then let the per-ticker path handle it
                time.sleep(RETRY_BACKOFF_SEC)
        for t in chunk:
            try:
                df = raw[t] if raw is not None and isinstance(raw.columns, pd.MultiIndex) else raw
                df = df[["Open", "High", "Low", "Close", "Volume"]].dropna(subset=["Close"])
            except Exception:  # noqa: BLE001
                df = None
            if df is None or df.empty:
                failed.append(t)
                continue
            df.index.name = "Date"
            _BATCH[t] = df
    return {"downloaded": len(todo) - len(failed), "failed": failed,
            "reused": len(tickers) - len(todo), "seconds": round(time.time() - started, 1)}


def _safe_download(ticker: str, **kwargs) -> pd.DataFrame | None:
    try:
        return yf.download(ticker, **kwargs)
    except Exception:  # noqa: BLE001 - a failed request is treated like an empty one
        return None


def _throttled_download(ticker: str, **kwargs) -> pd.DataFrame:
    time.sleep(random.uniform(*REQUEST_DELAY_RANGE))
    raw = _safe_download(ticker, **kwargs)
    if raw is None or raw.empty:
        time.sleep(RETRY_BACKOFF_SEC)
        raw = _safe_download(ticker, **kwargs)
    return raw


def _needs_full_refresh(cached: pd.DataFrame, raw: pd.DataFrame) -> bool:
    """True when overlapping days disagree (split/dividend). The last cached day is
    skipped because it may have been a partial intraday bar."""
    if cached is None or cached.empty or raw is None or raw.empty:
        return False
    overlap = cached.index.intersection(raw.index)
    overlap = overlap[overlap < cached.index.max()]
    if len(overlap) == 0:
        return False
    old = cached.loc[overlap, "Close"].astype(float)
    new = raw.loc[overlap, "Close"].astype(float)
    rel = ((new - old).abs() / old.replace(0, float("nan"))).max()
    return bool(rel is not None and rel == rel and rel > READJUST_TOLERANCE)


def fetch_ohlcv(ticker: str, years: int = 3, interval: str = "1d",
                 as_of: dt.date | None = None, use_cache: bool = True) -> pd.DataFrame:
    """
    Returns a DataFrame indexed by Date with Open/High/Low/Close/Volume,
    split/dividend-adjusted (yfinance's auto_adjust=True), truncated to
    `as_of` if given so back-tests / historical scans can't see the future.
    """
    cache_key = interval
    batched = _BATCH.get(ticker) if interval == "1d" and as_of is None else None
    if batched is not None:
        # Full history from the batch prefetch: already the newest prices, so no
        # cache merge or split re-adjust check is needed.
        LAST_FETCH_FRESH[ticker] = True
        return batched.copy()

    cached = cache.load(ticker, cache_key) if use_cache else None

    start = None
    if cached is not None and not cached.empty:
        start = cached.index.max() - pd.Timedelta(days=5)  # small overlap for adj-close revisions

    period = None if start is not None else f"{years}y"

    raw = _throttled_download(
        ticker,
        start=start.strftime("%Y-%m-%d") if start is not None else None,
        period=period,
        interval=interval,
        auto_adjust=True,
        progress=False,
        multi_level_index=False,
    )
    fresh = raw is not None and not raw.empty
    LAST_FETCH_FRESH[ticker] = bool(fresh)
    if fresh:
        raw = raw[["Open", "High", "Low", "Close", "Volume"]]
        raw.index.name = "Date"

    # Stage 1: a split or dividend re-adjusts Yahoo's whole history; appending the
    # new rows to the old cached basis would create a fake jump. Re-download in full.
    if fresh and cached is not None and _needs_full_refresh(cached, raw):
        full = _throttled_download(
            ticker, period=f"{years}y", interval=interval, auto_adjust=True,
            progress=False, multi_level_index=False,
        )
        if full is not None and not full.empty:
            full = full[["Open", "High", "Low", "Close", "Volume"]]
            full.index.name = "Date"
            if use_cache:
                cache.replace(ticker, cache_key, full)
            cached = None
            raw = full
        else:
            # The full re-download failed: saving the new rows would mix two price
            # bases in the cache for good. Keep the cache as is and report the
            # ticker as failed, so the next run tries again.
            fresh = False
            LAST_FETCH_FRESH[ticker] = False

    if fresh and use_cache and cached is not None:
        cache.save(ticker, cache_key, raw)
    elif fresh and use_cache and cached is None and start is None:
        cache.save(ticker, cache_key, raw)

    merged = raw if fresh else None
    if cached is not None:
        merged = pd.concat([cached, raw]) if fresh else cached
        merged = merged[~merged.index.duplicated(keep="last")].sort_index()

    if merged is None or merged.empty:
        return pd.DataFrame(columns=["Open", "High", "Low", "Close", "Volume"])

    if as_of is not None:
        merged = merged[merged.index.date <= as_of]

    return merged


def fetch_live_quotes_batch(tickers: list[str]) -> dict[str, float | None]:
    """
    ADDITIVE (added for watchlist_monitor -- see WATCHLIST_MONITOR_IMPLEMENTATION_REPORT.md).
    Does not change fetch_ohlcv/fetch_fundamentals above in any way.

    Batch last-price lookup for the Monitor's Intraday/EOD checks, using
    yfinance's own multi-ticker download instead of one request per
    ticker (per the execution prompt's "prefer batch quote requests"
    requirement). A single failed/delisted ticker never breaks the batch:
    it simply comes back as None in the result dict, which the Monitor's
    quote-failure handling already treats as a transient miss (logged,
    retried next run, never invalidates a setup).

    Returns {ticker: last_price_or_None}.
    """
    out: dict[str, float | None] = {t: None for t in tickers}
    if not tickers:
        return out
    time.sleep(random.uniform(*REQUEST_DELAY_RANGE))
    try:
        raw = yf.download(
            tickers=tickers,
            period="1d",
            interval="1m",
            progress=False,
            group_by="ticker",
            threads=True,
        )
    except Exception:  # noqa: BLE001 - a batch failure must degrade to "no quotes this run", never raise
        return out

    if raw is None or raw.empty:
        return out

    for ticker in tickers:
        try:
            if len(tickers) == 1:
                series = raw["Close"]
            else:
                series = raw[ticker]["Close"]
            series = series.dropna()
            if len(series):
                out[ticker] = float(series.iloc[-1])
        except Exception:  # noqa: BLE001 - per-ticker extraction failure -> None for that ticker only
            out[ticker] = None
    return out


def fetch_fundamentals(ticker: str) -> dict:
    """Returns {'price', 'market_cap', 'avg_volume'} using yfinance's fast_info where possible."""
    time.sleep(random.uniform(*REQUEST_DELAY_RANGE))
    t = yf.Ticker(ticker)
    try:
        fi = t.fast_info
        price = float(fi.get("lastPrice", float("nan")))
        market_cap = float(fi.get("marketCap", float("nan")))
        avg_volume = float(fi.get("threeMonthAverageVolume", float("nan")))
    except Exception:
        price = market_cap = avg_volume = float("nan")
    return {"ticker": ticker, "price": price, "market_cap": market_cap, "avg_volume": avg_volume}
