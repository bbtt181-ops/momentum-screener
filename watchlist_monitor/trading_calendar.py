"""
Market-session helpers for the Watchlist Monitor.

Per the execution prompt (section 23): all market-timing decisions use
`America/New_York` explicitly (via the stdlib `zoneinfo`, no new
dependency), never the host machine's local timezone. Display/notification
text may additionally show Israel time, but that is presentation only and
never feeds a decision.

Trading-day counting (section 14) reuses the scanner's OWN daily OHLCV
index -- the same DataFrame already fetched by the data provider for that
ticker (`scan_result["daily_df"]`) -- as the source of truth for "which
days the market was actually open", instead of a hardcoded NYSE holiday
table or naive Mon-Fri counting. This means holidays are correctly
excluded without adding a new dependency or a table that needs yearly
maintenance. If a daily_df isn't available on the cached result (e.g. an
older/lighter snapshot), this falls back to a plain business-day count and
that fallback is explicitly reported so it's never silently mistaken for
the precise count.
"""

from __future__ import annotations

import datetime as dt
from zoneinfo import ZoneInfo

NY_TZ = ZoneInfo("America/New_York")
ISRAEL_TZ = ZoneInfo("Asia/Jerusalem")


def now_ny() -> dt.datetime:
    return dt.datetime.now(NY_TZ)


def now_israel_display() -> dt.datetime:
    """Display-only. Never use this for scheduling/trigger decisions."""
    return dt.datetime.now(ISRAEL_TZ)


def is_market_hours(now: dt.datetime | None, open_hm: tuple[int, int], close_hm: tuple[int, int]) -> bool:
    """
    Weekday + time-of-day check in America/New_York. Does NOT account for
    US market holidays (a documented, minor gap -- see
    docs/WATCHLIST_MONITOR.md "Known limitations"): running the Intraday
    Monitor on a market holiday will simply fail to get fresh quotes for
    every ticker, which the quote-failure handling already treats safely
    (logged, retried next run, never invalidates a setup).
    """
    now = now or now_ny()
    if now.tzinfo is None:
        now = now.replace(tzinfo=NY_TZ)
    else:
        now = now.astimezone(NY_TZ)
    if now.weekday() >= 5:  # Saturday=5, Sunday=6
        return False
    open_t = now.replace(hour=open_hm[0], minute=open_hm[1], second=0, microsecond=0)
    close_t = now.replace(hour=close_hm[0], minute=close_hm[1], second=0, microsecond=0)
    return open_t <= now <= close_t


def is_eod_window(now: dt.datetime | None, close_hm: tuple[int, int], window_minutes: int) -> bool:
    now = now or now_ny()
    if now.tzinfo is None:
        now = now.replace(tzinfo=NY_TZ)
    else:
        now = now.astimezone(NY_TZ)
    if now.weekday() >= 5:
        return False
    close_t = now.replace(hour=close_hm[0], minute=close_hm[1], second=0, microsecond=0)
    window_start = close_t - dt.timedelta(minutes=window_minutes)
    return window_start <= now <= close_t


def trading_days_between(daily_df, start_date, end_date) -> tuple[int, str]:
    """
    Returns (count, method). `count` is the number of trading sessions in
    (start_date, end_date] -- i.e. sessions strictly after start_date, up
    to and including end_date -- using `daily_df`'s own DatetimeIndex when
    available. `method` is "ohlcv_index" (precise) or "business_day_fallback"
    (approximate, used only if daily_df is missing/empty).
    """
    start_date = _as_date(start_date)
    end_date = _as_date(end_date)
    if start_date is None or end_date is None:
        return 0, "unknown"

    if daily_df is not None and hasattr(daily_df, "index") and len(daily_df.index) > 0:
        try:
            idx_dates = [d.date() if hasattr(d, "date") else d for d in daily_df.index]
            count = sum(1 for d in idx_dates if start_date < d <= end_date)
            return count, "ohlcv_index"
        except Exception:  # noqa: BLE001 - fall through to the approximate method below
            pass

    # Fallback: plain business-day count (Mon-Fri), no holiday awareness.
    count = 0
    d = start_date
    while d < end_date:
        d = d + dt.timedelta(days=1)
        if d.weekday() < 5:
            count += 1
    return count, "business_day_fallback"


def _as_date(value):
    if value is None:
        return None
    if isinstance(value, dt.date) and not isinstance(value, dt.datetime):
        return value
    if isinstance(value, dt.datetime):
        return value.date()
    if isinstance(value, str):
        try:
            return dt.date.fromisoformat(value[:10])
        except ValueError:
            return None
    return None
