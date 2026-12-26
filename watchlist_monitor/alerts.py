"""
Alerting for the Watchlist Monitor.

Email: plain smtplib + MIMEText, same SMTP_HOST/PORT and the same
"sender/password/recipient passed in as plain args, read from .env by the
caller" pattern already used by notify.py / daily_scan.py / scan_watchdog.py.
Deliberately does NOT reuse notify.py's HTML-building functions (which are
built around a full multi-ticker scan-result email with an embedded photo
and quote) -- a single-setup trigger alert is a different, simpler shape,
and per the same reasoning already written into scan_watchdog.py's own
docstring ("a failure-detector that shares moving parts with what it's
supposed to catch failures in isn't reliable"), keeping this alert path
independent of notify.py/imagegen.py means a bug in the scan-summary email
pipeline can never also take down trigger alerts, and vice versa.

Calendar: reuses the SAME service account already set up for
ibd_universe.py / adam_log.py (adam-service-account.json) with an
ADDITIONAL scope (calendar) and an ADDITIONAL one-time authorization step
documented in docs/WATCHLIST_MONITOR.md (enable the Calendar API on the
same GCP project; share a calendar the user already has -- or creates
themselves -- with the service account's email). No calendar is ever
auto-created by this code, and if WATCHLIST_MONITOR_CALENDAR_ID is unset,
Calendar alerts are skipped and logged, never silently redirected to some
default calendar.

Both channels are called from run_monitor.py's `send_trigger_alerts()`
ONLY on a fresh READY->TRIGGERED transition, and ONLY if the corresponding
`*_alert_sent` flag on the Setup record is still False -- that flag, not
any in-memory/session state, is what makes re-running the Monitor safe.
"""

from __future__ import annotations

import datetime as dt
import smtplib
from email.mime.multipart import MIMEMultipart
from email.mime.text import MIMEText
from pathlib import Path
from urllib.parse import quote as _urlquote

from .models import Setup

SMTP_HOST = "smtp.gmail.com"
SMTP_PORT = 587


def _tradingview_chart_url(ticker: str) -> str:
    """Same daily-chart URL pattern used by app.py's Watchlist (READY) tab
    (see the 2026-08-26 build-status update) -- opens straight into the
    TradingView daily chart instead of the ticker's overview/summary page,
    and TradingView auto-resolves the exchange, so no EXCHANGE: prefix is
    needed here either."""
    return f"https://www.tradingview.com/chart/?symbol={_urlquote(ticker)}&interval=D"


def _format_alert_body(setup: Setup, scanner_version: str) -> str:
    # Date is the NY trading date the trigger was observed on (falls back to
    # today's UTC date if triggered_at is somehow unset) -- shown first, per
    # the same "Date before Ticker" convention already used in notify.py's
    # summary-email tables.
    if setup.triggered_at:
        try:
            alert_date = dt.datetime.fromisoformat(setup.triggered_at).date().isoformat()
        except ValueError:
            alert_date = setup.triggered_at[:10]
    else:
        alert_date = dt.datetime.now(dt.timezone.utc).date().isoformat()

    return (
        f"Date: {alert_date}\n"
        f"Ticker: {setup.ticker}\n"
        f"Chart: {_tradingview_chart_url(setup.ticker)}\n"
        f"Status: {setup.monitor_status}\n"
        f"Grade: {setup.grade}\n"
        f"Setup ID: {setup.setup_id}\n"
        f"First Leg Date: {setup.first_leg_date}\n"
        f"Setup Score: {setup.setup_score}\n"
        f"Current Price: {setup.last_price}\n"
        f"Ideal Entry: {setup.ideal_entry}\n"
        f"Trigger Price: {setup.trigger_price}\n"
        f"Recommended Stop: {setup.stop} ({setup.stop_method})\n"
        f"Stop %: {setup.stop_pct}\n"
        f"Maximum Chase Price: {setup.max_chase_price}\n"
        f"Triggered At (UTC): {setup.triggered_at}\n"
        f"Already above entry on first observation: {setup.first_observation_already_above_entry}\n"
        f"Scanner version: {scanner_version}\n"
        f"\n"
        f"This is an INTRADAY trigger. It has not yet been confirmed against\n"
        f"the scanner's own end-of-day breakout validation -- see the\n"
        f"Watchlist Monitor's EOD confirmation pass later today.\n"
        f"\n"
        f"This is an automated ALERT only. It is not an executed trade, and it\n"
        f"is not investment advice -- all trading decisions remain yours."
    )


def _format_alert_body_html(setup: Setup, scanner_version: str) -> str:
    """
    Same content and field order as _format_alert_body(), rendered as HTML
    so the ticker itself is a clickable link straight into the TradingView
    daily chart (user request, 2026-09-19) -- not just the separate "Chart:"
    URL line that the plain-text version relies on for auto-linkification.
    Sent as the HTML alternative alongside the plain-text version (see
    send_email_alert()), so clients that can't render HTML still get the
    plain "Chart: <url>" line to click/copy instead.
    """
    if setup.triggered_at:
        try:
            alert_date = dt.datetime.fromisoformat(setup.triggered_at).date().isoformat()
        except ValueError:
            alert_date = setup.triggered_at[:10]
    else:
        alert_date = dt.datetime.now(dt.timezone.utc).date().isoformat()

    chart_url = _tradingview_chart_url(setup.ticker)
    ticker_link = f'<a href="{chart_url}">{setup.ticker}</a>'

    lines = [
        f"Date: {alert_date}",
        f"Ticker: {ticker_link}",
        f"Status: {setup.monitor_status}",
        f"Grade: {setup.grade}",
        f"Setup ID: {setup.setup_id}",
        f"First Leg Date: {setup.first_leg_date}",
        f"Setup Score: {setup.setup_score}",
        f"Current Price: {setup.last_price}",
        f"Ideal Entry: {setup.ideal_entry}",
        f"Trigger Price: {setup.trigger_price}",
        f"Recommended Stop: {setup.stop} ({setup.stop_method})",
        f"Stop %: {setup.stop_pct}",
        f"Maximum Chase Price: {setup.max_chase_price}",
        f"Triggered At (UTC): {setup.triggered_at}",
        f"Already above entry on first observation: {setup.first_observation_already_above_entry}",
        f"Scanner version: {scanner_version}",
        "",
        "This is an INTRADAY trigger. It has not yet been confirmed against",
        "the scanner's own end-of-day breakout validation -- see the",
        "Watchlist Monitor's EOD confirmation pass later today.",
        "",
        "This is an automated ALERT only. It is not an executed trade, and it",
        "is not investment advice -- all trading decisions remain yours.",
    ]
    body_html = "<br>\n".join(lines)
    return f'<html><body style="font-family: sans-serif; font-size: 14px;">{body_html}</body></html>'


def send_email_alert(setup: Setup, scanner_version: str, sender: str, password: str,
                      recipient: str, dry_run: bool) -> tuple[bool, str]:
    """
    Idempotent at the caller level (run_monitor.py checks
    setup.email_alert_sent before calling this). Returns (sent, message).
    Never raises -- a failed send must be logged, not crash the run.
    """
    if setup.email_alert_sent:
        return False, "skipped -- already sent for this setup_id"
    if dry_run:
        return False, "DRY_RUN -- would send email alert"
    if not (sender and password and recipient):
        return False, "missing email credentials"

    subject = f"Momentum Alert — {setup.ticker} reached Ideal Entry"
    body = _format_alert_body(setup, scanner_version)
    body_html = _format_alert_body_html(setup, scanner_version)
    # multipart/alternative with the plain body first, HTML second -- per
    # RFC 2046 the LAST part is the one a capable client prefers to render,
    # so HTML (clickable ticker) is shown when supported, and clients that
    # can't render HTML fall back to the plain text (which still has its
    # own separate, auto-linkified "Chart: <url>" line -- see
    # _format_alert_body()).
    msg = MIMEMultipart("alternative")
    msg.attach(MIMEText(body, "plain", "utf-8"))
    msg.attach(MIMEText(body_html, "html", "utf-8"))
    msg["Subject"] = subject
    msg["From"] = sender
    msg["To"] = recipient

    try:
        with smtplib.SMTP(SMTP_HOST, SMTP_PORT, timeout=20) as server:
            server.starttls()
            server.login(sender, password)
            server.sendmail(sender, [recipient], msg.as_string())
        return True, f"Email sent to {recipient}."
    except Exception as e:  # noqa: BLE001 - alert failures must never corrupt setup state
        return False, f"Email FAILED: {e}"


def _calendar_service_service_account(service_account_path: Path):
    """Builds a Calendar API client from the SAME service account file used elsewhere in the repo."""
    from google.oauth2.service_account import Credentials
    from googleapiclient.discovery import build

    scopes = ["https://www.googleapis.com/auth/calendar"]
    creds = Credentials.from_service_account_file(str(service_account_path), scopes=scopes)
    return build("calendar", "v3", credentials=creds, cache_discovery=False)


def _calendar_service_oauth(client_secret_path: str, token_path: str):
    """
    Builds a Calendar API client authenticated AS THE USER (recommended
    production path -- see calendar_oauth.py). Never opens a browser
    itself; raises a clear, actionable RuntimeError if the one-time
    `authorize_google_calendar` step hasn't been completed yet.
    """
    from googleapiclient.discovery import build
    from . import calendar_oauth

    creds = calendar_oauth.load_or_refresh_credentials(client_secret_path, token_path)
    return build("calendar", "v3", credentials=creds, cache_discovery=False)


def _rfc3339_utc(value: dt.datetime) -> str:
    """Return a strict RFC3339 UTC timestamp with exactly one UTC designator."""
    if value.tzinfo is None:
        value = value.replace(tzinfo=dt.timezone.utc)
    value = value.astimezone(dt.timezone.utc)
    return value.isoformat().replace("+00:00", "Z")


def send_calendar_alert(setup: Setup, scanner_version: str, calendar_id: str,
                         service_account_path: Path, reminder_minutes: int,
                         dry_run: bool, auth_mode: str = "service_account",
                         oauth_client_secret_path: str = "", oauth_token_path: str = "") -> tuple[bool, str, str | None]:
    """
    Idempotent at the caller level. Returns (sent, message, event_id_or_None).

    `auth_mode`:
      - "service_account" (default): reuses adam-service-account.json;
        requires `calendar_id` to be a calendar explicitly shared with
        that service account. See docs/WATCHLIST_MONITOR.md for the
        documented reminder-reliability caveat with this mode.
      - "oauth_user": authenticates as the human user via a cached OAuth
        refresh token (see calendar_oauth.py); recommended for
        production. `calendar_id` is typically "primary".
    """
    if setup.calendar_alert_sent:
        return False, "skipped -- already sent for this setup_id", setup.calendar_event_id
    if dry_run:
        return False, f"DRY_RUN -- would create Calendar event (auth_mode={auth_mode})", None
    if not calendar_id:
        return False, ("skipped -- WATCHLIST_MONITOR_CALENDAR_ID is not set; see docs/WATCHLIST_MONITOR.md "
                        "'Google Calendar setup' before enabling Calendar alerts"), None

    try:
        if auth_mode == "oauth_user":
            service = _calendar_service_oauth(oauth_client_secret_path, oauth_token_path)
        else:
            if not service_account_path.exists():
                return False, f"skipped -- {service_account_path.name} not found", None
            service = _calendar_service_service_account(service_account_path)
        now = dt.datetime.now(dt.timezone.utc)
        event = {
            "summary": f"{setup.ticker} — Momentum Ideal Entry Triggered",
            "description": _format_alert_body(setup, scanner_version),
            "start": {"dateTime": _rfc3339_utc(now)},
            "end": {"dateTime": _rfc3339_utc(now + dt.timedelta(minutes=30))},
            "reminders": {
                "useDefault": False,
                "overrides": [{"method": "popup", "minutes": reminder_minutes}],
            },
        }
        created = service.events().insert(calendarId=calendar_id, body=event).execute()
        return True, "Calendar event created.", created.get("id")
    except Exception as e:  # noqa: BLE001 - alert failures must never corrupt setup state
        return False, f"Calendar FAILED: {e}", None
