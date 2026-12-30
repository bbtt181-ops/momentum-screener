"""
Forward tracking of the Setup Score (added 30.12.2026) -- validation, not trading.

Every scan logs its A+ / A / B results (date, ticker, score, grade, status,
entry, stop). The Track record view then measures, for each logged row:
  - forward return after 5 / 20 / 60 sessions, from the close of the scan's
    price date (so a pre-close scan is measured from that day's final close),
  - whether the entry was reached after the scan, and whether the stop was hit
    after the entry (and which came first).

Where the log lives:
  - data/track_record.csv locally (dashboard scans and local daily scans).
  - The cloud daily scan keeps the durable copy on the `track-record` branch
    of the GitHub repo (the workflow uploads it after each scan). load_log()
    merges that remote copy with the local file.
"""

from __future__ import annotations

import datetime as dt
import io
from pathlib import Path

import numpy as np
import pandas as pd

LOG_PATH = Path(__file__).resolve().parent / "data" / "track_record.csv"
REMOTE_URL = ("https://raw.githubusercontent.com/bbtt181-ops/momentum-screener/"
              "track-record/track_record.csv")
LOGGED_GRADES = ("A+", "A", "B")
HORIZONS = (5, 20, 60)
COLUMNS = ["scan_date", "scan_time", "source", "ticker", "score", "grade", "status",
           "price", "entry", "stop", "stop_pct"]


def rows_from_results(results: list[dict], scan_time: dt.datetime, source: str) -> pd.DataFrame:
    rows = []
    for r in results:
        if not r.get("ok") or r.get("grade") not in LOGGED_GRADES:
            continue
        bar = r.get("last_bar_date") or r.get("as_of")
        rows.append({
            "scan_date": str(bar), "scan_time": scan_time.isoformat(timespec="minutes"), "source": source,
            "ticker": r["ticker"], "score": r.get("setup_score"), "grade": r.get("grade"),
            "status": r.get("status"), "price": _round(r.get("price")), "entry": _round(r.get("ideal_entry")),
            "stop": _round(r.get("stop")), "stop_pct": _round(r.get("stop_pct")),
        })
    return pd.DataFrame(rows, columns=COLUMNS)


def _round(x, nd=4):
    try:
        return round(float(x), nd)
    except (TypeError, ValueError):
        return None


def _read_csv(source) -> pd.DataFrame:
    try:
        df = pd.read_csv(source, dtype={"scan_date": str, "ticker": str})
        return df[[c for c in COLUMNS if c in df.columns]]
    except Exception:  # noqa: BLE001 - a missing/broken log is an empty log
        return pd.DataFrame(columns=COLUMNS)


def _dedupe(df: pd.DataFrame) -> pd.DataFrame:
    """One row per (price date, ticker): the latest scan of that day wins."""
    if df.empty:
        return df
    df = df.sort_values("scan_time").drop_duplicates(["scan_date", "ticker"], keep="last")
    return df.sort_values(["scan_date", "ticker"]).reset_index(drop=True)


def load_remote() -> pd.DataFrame:
    try:
        import requests
        resp = requests.get(REMOTE_URL, timeout=15)
        if resp.status_code != 200:
            return pd.DataFrame(columns=COLUMNS)
        return _read_csv(io.StringIO(resp.text))
    except Exception:  # noqa: BLE001
        return pd.DataFrame(columns=COLUMNS)


def load_log(include_remote: bool = True) -> pd.DataFrame:
    frames = [_read_csv(LOG_PATH)] if LOG_PATH.exists() else []
    if include_remote:
        frames.append(load_remote())
    frames = [f for f in frames if not f.empty]
    if not frames:
        return pd.DataFrame(columns=COLUMNS)
    return _dedupe(pd.concat(frames, ignore_index=True))


def log_scan(results: list[dict], scan_time: dt.datetime, source: str,
             include_remote: bool = False) -> int:
    """Appends this scan's A+/A/B rows to data/track_record.csv. Never raises."""
    try:
        new = rows_from_results(results, scan_time, source)
        if new.empty:
            return 0
        old = load_log(include_remote=include_remote)
        merged = _dedupe(pd.concat([old, new], ignore_index=True) if not old.empty else new)
        LOG_PATH.parent.mkdir(parents=True, exist_ok=True)
        merged.to_csv(LOG_PATH, index=False)
        return len(new)
    except Exception:  # noqa: BLE001 - logging must never break a scan
        return 0


# ---------------------------------------------------------------- evaluation
def _fetch_history(tickers: list[str], start: dt.date) -> dict[str, pd.DataFrame]:
    import yfinance as yf

    out = {}
    if not tickers:
        return out
    raw = yf.download(tickers, start=(start - dt.timedelta(days=5)).isoformat(), interval="1d",
                      auto_adjust=True, group_by="ticker", threads=True, progress=False)
    for t in tickers:
        try:
            df = raw[t] if isinstance(raw.columns, pd.MultiIndex) else raw
            df = df[["Open", "High", "Low", "Close"]].dropna(subset=["Close"])
            if not df.empty:
                df.index = pd.to_datetime(df.index).tz_localize(None) if df.index.tz else pd.to_datetime(df.index)
                out[t] = df
        except Exception:  # noqa: BLE001
            continue
    return out


def evaluate_row(row: pd.Series, hist: pd.DataFrame | None) -> dict:
    out = {f"ret_{h}d": None for h in HORIZONS}
    out.update({"sessions": 0, "entry_hit": None, "stop_hit": None, "outcome": "no data"})
    if hist is None or hist.empty:
        return out
    day = pd.Timestamp(row["scan_date"])
    on_or_before = hist.loc[:day]
    if on_or_before.empty:
        return out
    base_close = float(on_or_before["Close"].iloc[-1])
    after = hist.loc[hist.index > day]
    out["sessions"] = len(after)
    for h in HORIZONS:
        if len(after) >= h:
            out[f"ret_{h}d"] = round((float(after["Close"].iloc[h - 1]) / base_close - 1) * 100, 2)

    entry, stop = row.get("entry"), row.get("stop")
    if entry is None or (isinstance(entry, float) and np.isnan(entry)):
        out["outcome"] = "no entry level"
        return out
    already_in = row.get("status") == "BREAKOUT" or base_close >= float(entry)
    entry_idx = None
    if already_in:
        entry_idx = -1
    else:
        hits = np.flatnonzero(after["High"].to_numpy() >= float(entry))
        entry_idx = int(hits[0]) if len(hits) else None
    out["entry_hit"] = entry_idx is not None
    if entry_idx is None:
        out["outcome"] = "entry not reached"
        return out
    if stop is None or (isinstance(stop, float) and np.isnan(stop)):
        out["outcome"] = "entered (no stop level)"
        return out
    # stop counts from the entry day on (from the first session after the scan if already entered)
    lows = after["Low"].to_numpy()[max(0, entry_idx):]
    stop_hits = np.flatnonzero(lows <= float(stop))
    out["stop_hit"] = bool(len(stop_hits))
    out["outcome"] = "entered, stop hit" if len(stop_hits) else "entered, stop not hit"
    return out


def evaluate(log: pd.DataFrame, history: dict[str, pd.DataFrame] | None = None) -> pd.DataFrame:
    if log is None or log.empty:
        return pd.DataFrame()
    log = log.copy()
    if history is None:
        start = pd.to_datetime(log["scan_date"]).min().date()
        history = _fetch_history(sorted(log["ticker"].unique()), start)
    evals = [evaluate_row(row, history.get(row["ticker"])) for _, row in log.iterrows()]
    return pd.concat([log.reset_index(drop=True), pd.DataFrame(evals)], axis=1)


def summarize(evaluated: pd.DataFrame) -> pd.DataFrame:
    """Per grade: count, average forward returns, % entry reached, % stopped after entry."""
    if evaluated is None or evaluated.empty:
        return pd.DataFrame()
    rows = []
    for grade in [g for g in LOGGED_GRADES if g in set(evaluated["grade"])]:
        g = evaluated[evaluated["grade"] == grade]
        row = {"Grade": grade, "Signals": len(g)}
        for h in HORIZONS:
            vals = g[f"ret_{h}d"].dropna()
            row[f"Avg {h}d %"] = round(vals.mean(), 2) if len(vals) else None
            row[f"Win {h}d %"] = round((vals > 0).mean() * 100, 0) if len(vals) else None
            row[f"n {h}d"] = len(vals)
        entered = g["entry_hit"].dropna()
        row["Entry reached %"] = round(entered.mean() * 100, 0) if len(entered) else None
        stopped = g.loc[g["entry_hit"] == True, "stop_hit"].dropna()  # noqa: E712
        row["Stopped after entry %"] = round(stopped.mean() * 100, 0) if len(stopped) else None
        rows.append(row)
    return pd.DataFrame(rows)
