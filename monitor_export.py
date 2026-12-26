"""
Writes a slim, pickle-free copy of the last scan for the local Watchlist
Monitor (watchlist_monitor/), which runs on the user's PC and has no other
way to see what the cloud daily scan found.

The daily-scan workflow runs this right after daily_scan.py and uploads the
file as the "monitor-scan" artifact; watchlist_monitor/cloud_scan.py
downloads the newest one.

Why not ship .cache/last_scan.pkl itself: it is ~50 MB (a full OHLCV frame
per ticker) and a pickle made by the runner's pandas may not load on the
PC's pandas. The monitor only needs the fields below plus the trading dates
of each ticker's daily frame (for trading-day counts), so that is all that
goes in: plain JSON, gzip-compressed, a few hundred KB.

Usage: python monitor_export.py OUT_PATH [--input PATH_TO_last_scan.pkl]
Exit code 0 also when there is no scan to export (holiday / weekend skip):
the workflow's upload step simply finds no file.
"""

from __future__ import annotations

import datetime as dt
import gzip
import json
import pickle
import sys
from pathlib import Path
from zoneinfo import ZoneInfo

import scan_cache

FORMAT_VERSION = 1
# Every field the monitor reads from a scan result (see watchlist_monitor/
# lifecycle.py and models.py). daily_df is replaced by "daily_dates".
FIELDS = ("ok", "ticker", "status", "as_of", "atr", "grade", "setup_score", "ideal_entry",
          "resistance", "stop", "stop_method", "stop_pct", "first_leg", "consolidation", "error")
DAILY_DATES_KEPT = 260  # ~1 trading year, far more than any expiration window
SCAN_TZ = ZoneInfo("Asia/Jerusalem")  # daily_scan.py runs with TZ=Asia/Jerusalem and stores naive local time


def _json_default(o):
    # numpy scalars -> Python scalars; dates/Timestamps -> str(), the same
    # str() the monitor uses when it builds setup IDs (models.make_setup_id).
    if hasattr(o, "item") and callable(o.item):
        try:
            return o.item()
        except (ValueError, TypeError):
            pass
    return str(o)


def _daily_dates(df) -> list[str] | None:
    if df is None or not hasattr(df, "index") or len(df.index) == 0:
        return None
    return [str(d.date() if hasattr(d, "date") else d) for d in df.index[-DAILY_DATES_KEPT:]]


def build_payload(cached: dict) -> dict:
    scan_time = cached.get("scan_time")
    if isinstance(scan_time, dt.datetime) and scan_time.tzinfo is None:
        scan_time = scan_time.replace(tzinfo=SCAN_TZ)
    results = []
    for r in cached.get("results") or []:
        slim = {k: r[k] for k in FIELDS if k in r}
        dates = _daily_dates(r.get("daily_df"))
        if dates:
            slim["daily_dates"] = dates
        results.append(slim)
    return {
        "format": FORMAT_VERSION,
        "scan_time": scan_time.isoformat() if isinstance(scan_time, dt.datetime) else None,
        "source": cached.get("source"),
        "results": results,
    }


def main(argv: list[str]) -> int:
    if not argv or argv[0].startswith("--"):
        print(__doc__)
        return 1
    out_path = Path(argv[0])
    if "--input" in argv:
        with open(argv[argv.index("--input") + 1], "rb") as f:
            cached = pickle.load(f)
    else:
        cached = scan_cache.load_last_scan()
    if not cached or not cached.get("results"):
        print("No scan to export (no cached scan this run) -- nothing written.")
        return 0
    payload = build_payload(cached)
    with gzip.open(out_path, "wt", encoding="utf-8") as f:
        json.dump(payload, f, default=_json_default)
    print(f"Exported {len(payload['results'])} result(s), scan_time={payload['scan_time']} -> {out_path} "
          f"({out_path.stat().st_size // 1024} KB)")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
