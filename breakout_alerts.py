"""
Breakout alerts -- the simplified daily email (cfg.alert_mode == "breakout").

Why this exists: a 7-year back-test (2019-2026, 288 stocks) showed the 0-100
Setup Score and its A+/A grades do not predict what happens next. The only
signal with a (small) edge was an actual breakout out of the base, and only
while the broad market was in an uptrend (SPY above its 200-day average).

So in this mode the daily email:
  - alerts only on stocks whose status is BREAKOUT today (closed through the
    base's entry level today) -- no grades;
  - checks the market first: if SPY is below its 200-day average, the
    breakouts are held back (listed in one line, not alerted), unless
    cfg.breakout_alert_when_market_down == "send";
  - shows each alert's stop and stop % so the decision stays with you
    (a wide stop is no longer a reason to drop a stock: in the test, breakouts
    with stops wider than 8% did better than tight ones);
  - lists READY stocks (close to entry) as a short "for watching only" list.

The email is still sent on every scheduled run, so "no breakouts today" still
confirms the scan ran (the watchdog looks for the "Email sent:" log line).
"""

from __future__ import annotations

import datetime as dt
import random
import smtplib
from email.mime.image import MIMEImage
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from urllib.parse import quote as _urlquote

import mail_relay

SMTP_HOST = "smtp.gmail.com"
MAX_CHARTS = 6                     # charts per email (alerted first, then low volume)
SMTP_PORT = 587


# ---------------------------------------------------------------- market check
def market_regime(cfg, fetch=None) -> dict:
    """
    Returns {"known": bool, "up": bool|None, "close": float, "sma": float, "date": date}.
    `fetch(symbol)` returns a daily OHLCV DataFrame; defaults to the scanner's own fetch,
    so it uses the same data source and cache as every other ticker.
    """
    symbol = cfg.market_filter_symbol
    days = int(cfg.market_filter_sma_days)
    try:
        if fetch is None:
            import scanner
            df = scanner._fetch_daily(symbol, cfg, None)
        else:
            df = fetch(symbol)
        close = df["Close"].dropna()
        if len(close) < days:
            return {"known": False, "up": None, "reason": f"only {len(close)} days of {symbol}"}
        sma = float(close.iloc[-days:].mean())
        last = float(close.iloc[-1])
        last_date = close.index[-1].date()
        try:
            import data_guard
            if data_guard.is_stale(last_date, None, data_guard.expected_session_date()):
                return {"known": False, "up": None, "reason": f"{symbol} data is old ({last_date})",
                        "close": last, "sma": sma, "date": last_date}
        except Exception:  # noqa: BLE001 - the freshness check is a bonus, never a blocker
            pass
        return {"known": True, "up": last > sma, "close": last, "sma": sma, "date": last_date}
    except Exception as e:  # noqa: BLE001
        return {"known": False, "up": None, "reason": f"could not read {symbol}: {e}"}


# ---------------------------------------------------------------- selection
def select_breakouts(results: list[dict]) -> list[dict]:
    rows = [r for r in results if r.get("ok") and r.get("status") == "BREAKOUT"]
    return sorted(rows, key=lambda r: r["ticker"])   # alphabetical: the order means nothing


def select_ready(results: list[dict], limit: int) -> list[dict]:
    # For watching only, with the stop % next to it. Since 30.12.2026 a REJECT grade is never
    # READY (scoring/grade_rules.py), so rejected stocks no longer appear here.
    rows = [r for r in results if r.get("ok") and r.get("status") == "READY"]
    rows.sort(key=lambda r: r.get("distance_to_entry_pct") if r.get("distance_to_entry_pct") is not None else -99,
              reverse=True)
    return rows[:max(0, int(limit))]


def alerts_and_held(breakouts: list[dict], regime: dict, cfg) -> tuple[list[dict], list[dict]]:
    """Splits today's breakouts into (alerted, held back by the market filter)."""
    if regime.get("known") and regime.get("up") is False and cfg.breakout_alert_when_market_down != "send":
        return [], breakouts
    return breakouts, []


def _rel_volume(r: dict):
    try:
        return float((r.get("volume") or {}).get("RelativeVolume"))
    except (TypeError, ValueError):
        return None


def split_low_volume(alerts: list[dict], cfg) -> tuple[list[dict], list[dict]]:
    """Splits alerted breakouts into (volume ok, low volume). Unknown volume stays alerted."""
    minimum = float(getattr(cfg, "breakout_alert_min_rel_volume", 0) or 0)
    if minimum <= 0:
        return alerts, []
    low = [r for r in alerts if _rel_volume(r) is not None and _rel_volume(r) < minimum]
    return [r for r in alerts if r not in low], low


# ---------------------------------------------------------------- formatting
def _f(x, nd=2, suffix=""):
    try:
        return f"{float(x):,.{nd}f}{suffix}"
    except (TypeError, ValueError):
        return "—"


def _distance(r: dict) -> str:
    """distance_to_entry_pct is a fraction (-0.0036), shown as a percent (-0.36%)."""
    d = r.get("distance_to_entry_pct")
    return _f(d * 100 if d is not None else None, 2, "%")


def _ltr(value: str) -> str:
    """Keeps a number (minus sign, %) in the right order inside right-to-left HTML."""
    return f'<span dir="ltr">{value}</span>'


def _ticker_link(ticker: str) -> str:
    """Ticker that opens its daily TradingView chart (TradingView writes BRK-B as BRK.B)."""
    symbol = _urlquote(ticker.replace("-", "."))
    return (f'<a href="https://www.tradingview.com/chart/?symbol={symbol}&amp;interval=D" target="_blank" dir="ltr" '
            f'style="color:#7db4ff;font-weight:bold;text-decoration:underline;">{ticker}</a>')


def _row_facts(r: dict) -> dict:
    cons = r.get("consolidation") or {}
    vol = r.get("volume") or {}
    depth = cons.get("depth_pct")
    return {
        "ticker": r["ticker"],
        "close": _f(r.get("price")),
        "entry": _f(r.get("ideal_entry")),
        "stop": _f(r.get("stop")),
        "stop_pct": _f(r.get("stop_pct"), 1, "%"),
        "relvol": _f(vol.get("RelativeVolume"), 1, "x"),
        "depth": _f(depth * 100 if depth is not None and depth <= 1 else depth, 0, "%"),
        "days": str(cons.get("days") or "—"),
    }


def _market_line(regime: dict, cfg) -> str:
    sym, days = cfg.market_filter_symbol, cfg.market_filter_sma_days
    if not regime.get("known"):
        return f"מצב השוק לא ידוע היום ({regime.get('reason', '')}), ולכן ההתראות נשלחות בלי סינון שוק."
    word = "מעל ל" if regime["up"] else "מתחת ל"
    return (f"{sym} סגר על {_f(regime['close'])}, {word}ממוצע {days} הימים ({_f(regime['sma'])}).")


def build_subject(alerts: list[dict], held: list[dict], low_volume: list[dict] | None = None) -> str:
    if alerts:
        return f"🚀 Momentum Screener: {len(alerts)} breakout(s) today"
    if low_volume:
        return f"📉 Momentum Screener: {len(low_volume)} breakout(s) on low volume -- no alert"
    if held:
        return f"🛑 Momentum Screener: market below 200-day average -- {len(held)} breakout(s) held back"
    return "🔍 Momentum Screener: Daily scan complete -- no breakouts today"


def _low_volume_line(low_volume: list[dict], cfg) -> str:
    return (f"פרצו בווליום נמוך (מתחת ל-{_f(cfg.breakout_alert_min_rel_volume, 1, 'x')}, בלי התראה): ")


def build_plain_text(alerts, held, ready, regime, cfg, scan_stats, low_volume=None) -> str:
    low_volume = low_volume or []
    lines = [_market_line(regime, cfg), ""]
    if scan_stats and scan_stats.get("intraday_note"):
        lines = ["⏱️ " + scan_stats["intraday_note"]] + lines
    if alerts or low_volume:
        if alerts:
            lines.append(f"פריצות היום ({len(alerts)}):")
            for r in map(_row_facts, alerts):
                lines.append(f"- {r['ticker']}: סגירה {r['close']}, כניסה {r['entry']}, סטופ {r['stop']} "
                             f"({r['stop_pct']}), ווליום יחסי {r['relvol']}, בסיס {r['days']} ימים בעומק {r['depth']}")
        else:
            lines.append("אין פריצות עם ווליום מספיק היום.")
        if low_volume:
            lines.append(_low_volume_line(low_volume, cfg) + ", ".join(
                f"{x['ticker']} ({x['relvol']})" for x in map(_row_facts, low_volume)))
    elif held:
        lines.append("השוק בירידה, ולכן אין התראות היום. בבדיקה על 7 שנים, פריצות במצב כזה היו חלשות.")
        lines.append("פרצו היום (לידיעה בלבד): " + ", ".join(r["ticker"] for r in held))
    else:
        lines.append("אין פריצות היום.")
    if ready:
        lines += ["", "קרובות לכניסה (למעקב בלבד):"]
        for r in ready:
            lines.append(f"- {r['ticker']}: \u200e{_distance(r)} מהכניסה {_f(r.get('ideal_entry'))}, "
                         f"סטופ {_f(r.get('stop_pct'), 1, '%')}")
    if scan_stats:
        lines += ["", f"נסרקו {scan_stats.get('total', '?')} מניות, {scan_stats.get('scored', '?')} נבדקו, "
                      f"{scan_stats.get('skipped', 0)} דולגו."]
    return "\n".join("\u200f" + line if line else line for line in lines)   # RLM: right-to-left lines


def _row_date(r: dict) -> str:
    """Date of the prices in the row (not the day the email was sent)."""
    value = r.get("as_of")
    return value.strftime("%d/%m/%Y") if hasattr(value, "strftime") else "—"


def _usd(x) -> str:
    text = _f(x)
    return text if text == "—" else f"${text}"


def _table_html(headers: list[str], rows: list[list[str]]) -> str:
    """Same rounded dark table as the earlier emails (notify.py)."""
    th = "padding:10px 8px;text-align:right;color:#c9c9e0;font-size:12px;"
    td = "padding:10px 8px;text-align:right;border-bottom:1px solid #2a2a3d;color:#f5f5f7;font-size:13px;white-space:nowrap;"
    head = "".join(f'<th style="{th}">{h}</th>' for h in headers)
    body = "".join("<tr>" + "".join(f'<td style="{td}">{c}</td>' for c in row) + "</tr>" for row in rows)
    return (f'<table role="presentation" dir="rtl" width="100%" cellpadding="0" cellspacing="0" '
            f'style="border-collapse:collapse;background-color:#1f1f30;border-radius:10px;overflow:hidden;">'
            f'<tr style="background-color:#2a2a40;">{head}</tr>{body}</table>')


def _section(content: str, padding: str) -> str:
    return f'<tr><td dir="rtl" style="padding:{padding};text-align:right;">{content}</td></tr>'


def _charts_html(charts: list[tuple[str, str]]) -> str:
    """One image per (ticker, content-id): daily candles with the entry and stop lines."""
    title = ('<h3 style="margin:0 0 10px 0;color:#ffffff;font-size:16px;">'
             '📈 גרפים: קו כניסה (ירוק מקווקו) וסטופ (אדום)</h3>')
    imgs = "".join(
        f'<a href="https://www.tradingview.com/chart/?symbol={_urlquote(t.replace("-", "."))}&amp;interval=D" '
        f'target="_blank"><img src="cid:{cid}" width="548" alt="{t}" '
        f'style="display:block;width:100%;max-width:548px;border-radius:10px;margin:0 0 14px 0;" /></a>'
        for t, cid in charts)
    return title + imgs


def build_html(alerts, held, ready, regime, cfg, scan_stats, quote: str | None, image_cid: str | None,
               low_volume=None, charts=None) -> str:
    """Same look as the earlier emails: image, quote, headline, rounded tables, footer."""
    low_volume = low_volume or []
    def tickers(rows):
        return ", ".join(_ticker_link(r["ticker"]) for r in rows)

    def grey(text, bottom=12):
        return f'<p style="margin:0 0 {bottom}px 0;color:#a8a8bd;font-size:14px;line-height:1.6;">{text}</p>'

    if alerts:
        headline = f"🚀 {len(alerts)} פריצות היום"
    elif low_volume:
        headline = "📉 היו פריצות היום, אבל בווליום נמוך"
    elif held:
        headline = "🛑 השוק בירידה, ולכן אין התראות היום"
    elif ready:
        headline = "📋 אין פריצות היום, אבל יש מניות קרובות לכניסה"
    else:
        headline = "🔍 אין פריצות היום"

    intro = ""
    if quote:
        intro += ('<p dir="rtl" style="margin:0 0 18px 0;font-size:17px;line-height:1.6;color:#e8e8f0;'
                  f'font-style:italic;text-align:center;">"{quote}"</p>')
    intro += f'<h2 style="margin:0 0 8px 0;color:#ffffff;font-size:20px;">{headline}</h2>'
    if scan_stats:
        intro += grey(f'נסרקו {scan_stats.get("total", "?")} מניות ({scan_stats.get("scored", "?")} נבדקו, '
                      f'{scan_stats.get("skipped", 0)} דולגו).', bottom=4)
    intro += grey(_market_line(regime, cfg), bottom=4)
    if scan_stats and scan_stats.get("intraday_note"):
        intro += ('<p style="margin:8px 0 4px 0;color:#ffcc66;font-size:13px;line-height:1.6;">'
                  f'⏱️ {scan_stats["intraday_note"]}</p>')

    sections = [_section(intro, "22px 26px 14px 26px")]
    if alerts:
        rows = []
        for r in alerts:
            x = _row_facts(r)
            rows.append([_ltr(_row_date(r)), _ticker_link(r["ticker"]), _ltr(_usd(r.get("price"))),
                         _ltr(_usd(r.get("ideal_entry"))), _ltr(_usd(r.get("stop"))), _ltr(x["stop_pct"]),
                         _ltr(x["relvol"]), _ltr(f'{x["days"]}d / {x["depth"]}')])
        sections.append(_section(grey(tickers(alerts)) + _table_html(
            ["Date", "Ticker", "Price", "Ideal Entry", "Stop", "Stop %", "Rel Vol", "Base"], rows), "0 26px 26px 26px"))
    if low_volume:
        sections.append(_section(grey(_low_volume_line(low_volume, cfg) + ", ".join(
            f'{_ticker_link(r["ticker"])} {_ltr(_row_facts(r)["relvol"])}' for r in low_volume), bottom=0),
            "0 26px 20px 26px"))
    if charts:
        sections.append(_section(_charts_html(charts), "0 26px 16px 26px"))
    if held and not alerts and not low_volume:
        sections.append(_section(
            grey("בבדיקה על 7 שנים, פריצות כשהשוק מתחת לממוצע 200 הימים היו חלשות.", bottom=4)
            + grey("פרצו היום (לידיעה בלבד): " + tickers(held), bottom=0), "0 26px 26px 26px"))
    if ready:
        rows = [[_ltr(_row_date(r)), _ticker_link(r["ticker"]), _ltr(_usd(r.get("price"))),
                 _ltr(_usd(r.get("resistance"))), _ltr(_usd(r.get("ideal_entry"))), _ltr(_distance(r)),
                 _ltr(_usd(r.get("stop"))), _ltr(_f(r.get("stop_pct"), 1, "%"))] for r in ready]
        title = (f'<h3 style="margin:0 0 4px 0;color:#ffffff;font-size:16px;">'
                 f'📋 {len(ready)} מניות קרובות לכניסה (למעקב בלבד)</h3>')
        sections.append(_section(title + grey(tickers(ready)) + _table_html(
            ["Date", "Ticker", "Price", "Resistance", "Ideal Entry", "Distance", "Stop", "Stop %"], rows),
            "4px 26px 26px 26px"))

    image = (f'<tr><td style="padding:0;"><img src="cid:{image_cid}" width="100%" alt="" '
             f'style="display:block;border-radius:14px;max-height:260px;object-fit:cover;" /></td></tr>'
             if image_cid else "")
    footer = ('<tr><td dir="rtl" style="padding:0 26px 24px 26px;"><p style="margin:0;color:#6b6b80;font-size:12px;text-align:center;">'
              'Momentum First-Leg Breakout Screener -- זה כלי לסינון, לא ייעוץ השקעות. תמיד תבדוק בעצמך לפני כניסה.</p></td></tr>')
    return ('<html dir="rtl" lang="he"><body style="margin:0;padding:0;background-color:#0f0f17;font-family:Arial, Helvetica, sans-serif;">'
            '<table role="presentation" dir="rtl" width="100%" cellpadding="0" cellspacing="0" style="background-color:#0f0f17;padding:24px 0;">'
            '<tr><td align="center"><table role="presentation" dir="rtl" width="600" cellpadding="0" cellspacing="0" '
            'style="background-color:#181826;border-radius:18px;overflow:hidden;direction:rtl;text-align:right;">'
            + image + "".join(sections) + footer + "</table></td></tr></table></body></html>")


# ---------------------------------------------------------------- sending
def send_breakout_email(sender: str, password: str, recipient: str, alerts: list[dict], held: list[dict],
                        ready: list[dict], regime: dict, cfg, scan_stats: dict | None = None,
                        smtp_factory=None, low_volume=None) -> tuple[bool, str]:
    quote = image_bytes = None
    try:
        import notify
        quote = random.choice(notify.MOTIVATIONAL_QUOTES)
        import imagegen
        image_bytes = imagegen.generate_image_bytes()
    except Exception:  # noqa: BLE001 - decoration must never block the alert
        pass
    image_cid = "header_image" if image_bytes else None

    chart_parts = []                   # (ticker, content-id, png bytes)
    try:
        import chart_image
        for r in (list(alerts) + list(low_volume or []))[:MAX_CHARTS]:
            png = chart_image.render_levels_chart(r["ticker"], r.get("daily_df"), r.get("ideal_entry"),
                                                  r.get("stop"), stop_pct=r.get("stop_pct"))
            if png:
                chart_parts.append((r["ticker"], f"chart_{len(chart_parts)}", png))
    except Exception:  # noqa: BLE001 - a chart must never block the alert
        pass

    msg = MIMEMultipart("related")
    msg["Subject"] = build_subject(alerts, held, low_volume)
    msg["From"] = sender
    msg["To"] = recipient
    alt = MIMEMultipart("alternative")
    alt.attach(MIMEText(build_plain_text(alerts, held, ready, regime, cfg, scan_stats, low_volume),
                        "plain", "utf-8"))
    alt.attach(MIMEText(build_html(alerts, held, ready, regime, cfg, scan_stats, quote, image_cid,
                                   low_volume, [(t, cid) for t, cid, _ in chart_parts]), "html", "utf-8"))
    msg.attach(alt)
    if image_bytes:
        img = MIMEImage(image_bytes, _subtype="jpeg")
        img.add_header("Content-ID", f"<{image_cid}>")
        img.add_header("Content-Disposition", "inline", filename="header.jpg")
        msg.attach(img)
    for t, cid, png in chart_parts:
        part = MIMEImage(png, _subtype="png")
        part.add_header("Content-ID", f"<{cid}>")
        part.add_header("Content-Disposition", "inline", filename=f"{t}.png")
        msg.attach(part)
    try:
        # GitHub Actions runners can't reach Gmail SMTP -> use the HTTPS relay there.
        if smtp_factory is None and mail_relay.is_configured():
            mail_relay.send_raw(msg.as_string())
            return True, f"{msg['Subject']} -> {recipient}"
        factory = smtp_factory or (lambda: smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20))
        with factory() as server:
            server.starttls()
            server.login(sender, password)
            server.sendmail(sender, [recipient], msg.as_string())
        return True, f"{msg['Subject']} -> {recipient}"
    except Exception as e:  # noqa: BLE001
        return False, f"{type(e).__name__}: {e}"
