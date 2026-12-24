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


def now_ny() -> pd.Timestamp:
    return pd.Timestamp.now(tz=NY_TZ)


def is_weekend_ny(now: pd.Timestamp | None = None) -> bool:
    now = now if now is not None else now_ny()
    return now.weekday() >= 5


def expected_session_date(now: pd.Timestamp | None = None) -> dt.date:
    """Latest weekday whose session has opened in New York (holidays not known here)."""
    now = now if now is not None else now_ny()
    d = now.date()
    if now.weekday() < 5 and (now.hour, now.minute) < (9, 30):
        d -= dt.timedelta(days=1)
    while d.weekday() >= 5:
        d -= dt.timedelta(days=1)
    return d


def business_days_behind(last_bar: dt.date | None, expected: dt.date) -> int | None:
    if last_bar is None:
        return None
    if last_bar >= expected:
        return 0
    return int(np.busday_count(last_bar, expected))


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
