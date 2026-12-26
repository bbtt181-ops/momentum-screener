"""
Stage 1 data guards (added 19.12.2026).

- Stale data: a ticker is stale when its download failed this run, or when its
  last daily bar is more than one business day older than the latest New York
  session. If too many tickers are stale (for example when an antivirus such as
  Norton blocks Yahoo's certificate), the daily scan sends a short warning email
  instead of setups built on old prices.
- Weekend: the scheduled scan does nothing on Saturday/Sunday (New York time).
- Liquidity: price and average volume filters from config, computed from the
  bars that were already downloaded (no extra network calls).
"""

from __future__ import annotations

import datetime as dt
import smtplib
from email.mime.text import MIMEText

import numpy as np
import pandas as pd

import mail_relay

NY_TZ = "America/New_York"
STALE_MAX_BUSINESS_DAYS_BEHIND = 1     # allows one market holiday
STALE_SHARE_ABORT = 0.20               # more than 20% stale -> stop, warn instead of alerting


def _observed(d: dt.date) -> dt.date:
    """Saturday holiday -> Friday, Sunday holiday -> Monday (NYSE rule)."""
    if d.weekday() == 5:
        return d - dt.timedelta(days=1)
    if d.weekday() == 6:
        return d + dt.timedelta(days=1)
    return d


def _nth_weekday(year: int, month: int, weekday: int, n: int) -> dt.date:
    """n-th weekday (Mon=0) of the month; n=-1 is the last one."""
    if n > 0:
        d = dt.date(year, month, 1)
        d += dt.timedelta(days=(weekday - d.weekday()) % 7)
        return d + dt.timedelta(weeks=n - 1)
    nxt = dt.date(year + (month == 12), month % 12 + 1, 1)
    d = nxt - dt.timedelta(days=1)
    return d - dt.timedelta(days=(d.weekday() - weekday) % 7)


def nyse_holidays(year: int) -> set[dt.date]:
    """Full-day NYSE closures for a year (regular rules; one-off closures are not included)."""
    from dateutil.easter import easter
    days = {
        _nth_weekday(year, 1, 0, 3),                 # Martin Luther King Jr. Day
        _nth_weekday(year, 2, 0, 3),                 # Washington's Birthday
        easter(year) - dt.timedelta(days=2),         # Good Friday
        _nth_weekday(year, 5, 0, -1),                # Memorial Day
        _observed(dt.date(year, 7, 4)),              # Independence Day
        _nth_weekday(year, 9, 0, 1),                 # Labor Day
        _nth_weekday(year, 11, 3, 4),                # Thanksgiving
        _observed(dt.date(year, 12, 25)),            # Christmas
    }
    if year >= 2022:
        days.add(_observed(dt.date(year, 6, 19)))   # Juneteenth
    new_year = dt.date(year, 1, 1)
    if new_year.weekday() != 5:                      # a Saturday New Year's Day is not made up on Friday
        days.add(_observed(new_year))
    return days


def nyse_early_closes(year: int) -> set[dt.date]:
    """Regular 13:00 closes: day before Independence Day, day after Thanksgiving, Christmas Eve."""
    days = {_nth_weekday(year, 11, 3, 4) + dt.timedelta(days=1)}
    july3, dec24 = dt.date(year, 7, 3), dt.date(year, 12, 24)
    if july3.weekday() < 4 and july3 not in nyse_holidays(year):    # Mon-Thu, not the observed holiday
        days.add(july3)
    if dec24.weekday() < 5 and dec24 not in nyse_holidays(year):
        days.add(dec24)
    return days


def session_fraction(now: pd.Timestamp | None = None) -> float | None:
    """Share of today's regular session already traded (0-1), or None when the market is not open now."""
    now = now if now is not None else now_ny()
    d = now.date()
    if not is_trading_day(d):
        return None
    open_min = 9 * 60 + 30
    close_min = 13 * 60 if d in nyse_early_closes(d.year) else 16 * 60
    minute = now.hour * 60 + now.minute
    if minute <= open_min or minute >= close_min:
        return None
    return (minute - open_min) / (close_min - open_min)


def is_trading_day(d: dt.date) -> bool:
    return d.weekday() < 5 and d not in nyse_holidays(d.year)


def is_market_holiday_ny(now: pd.Timestamp | None = None) -> bool:
    """True on a weekday when the NYSE is closed for a holiday (New York date)."""
    now = now if now is not None else now_ny()
    d = now.date()
    return d.weekday() < 5 and d in nyse_holidays(d.year)


def now_ny() -> pd.Timestamp:
    return pd.Timestamp.now(tz=NY_TZ)


def is_weekend_ny(now: pd.Timestamp | None = None) -> bool:
    now = now if now is not None else now_ny()
    return now.weekday() >= 5


def expected_session_date(now: pd.Timestamp | None = None) -> dt.date:
    """Latest NYSE trading day whose session has opened in New York (weekends and holidays skipped)."""
    now = now if now is not None else now_ny()
    d = now.date()
    if is_trading_day(d) and (now.hour, now.minute) < (9, 30):
        d -= dt.timedelta(days=1)
    while not is_trading_day(d):
        d -= dt.timedelta(days=1)
    return d


def business_days_behind(last_bar: dt.date | None, expected: dt.date) -> int | None:
    if last_bar is None:
        return None
    if last_bar >= expected:
        return 0
    holidays = sorted(nyse_holidays(last_bar.year) | nyse_holidays(expected.year))
    return int(np.busday_count(last_bar, expected, holidays=holidays))


def is_stale(last_bar: dt.date | None, fresh: bool | None, expected: dt.date) -> bool:
    if fresh is False:
        return True
    behind = business_days_behind(last_bar, expected)
    return behind is None or behind > STALE_MAX_BUSINESS_DAYS_BEHIND


def liquidity_reason(daily: pd.DataFrame, cfg) -> str | None:
    """Returns a skip reason if the stock fails the price / volume filter, else None."""
    if daily is None or daily.empty:
        return None
    last_close = float(daily["Close"].iloc[-1])
    if last_close < cfg.min_price:
        return f"filtered: price ${last_close:.2f} < ${cfg.min_price:.2f}"
    avg_vol = float(daily["Volume"].tail(50).mean())
    if avg_vol < cfg.min_avg_volume:
        return f"filtered: 50-day avg volume {avg_vol:,.0f} < {cfg.min_avg_volume:,.0f}"
    return None


def send_stale_warning(sender: str, password: str, recipient: str, stats: dict) -> tuple[bool, str]:
    subject = "⚠️ Momentum Screener: הסריקה נעצרה - הנתונים לא עדכניים"
    body = (
        "הסריקה היומית נעצרה ולא שלחה סטאפים, כי המחירים שהתקבלו לא עדכניים.\n\n"
        f"מניות עם נתונים ישנים או הורדה שנכשלה: {stats.get('stale', 0)} מתוך {stats.get('checked', 0)}\n"
        f"תאריך הנתונים הנפוץ: {stats.get('common_last_bar')}\n"
        f"תאריך המסחר הצפוי: {stats.get('expected')}\n\n"
        "סיבה אפשרית: חסימת הורדות (למשל אנטי-וירוס כמו Norton), בעיית אינטרנט או תקלה ב-Yahoo.\n"
        "פרטים בקובץ daily_scan.log."
    )
    msg = MIMEText(body, "plain", "utf-8")
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = recipient
    try:
        # GitHub Actions runners can't reach Gmail SMTP -> use the HTTPS relay there.
        if mail_relay.is_configured():
            mail_relay.send_raw(msg.as_string())
            return True, "stale-data warning sent"
        with smtplib.SMTP_SSL("smtp.gmail.com", 465, timeout=30) as s:
            s.login(sender, password)
            s.sendmail(sender, [recipient], msg.as_string())
        return True, "stale-data warning sent"
    except Exception as e:  # noqa: BLE001
        return False, f"stale-data warning failed: {e}"
