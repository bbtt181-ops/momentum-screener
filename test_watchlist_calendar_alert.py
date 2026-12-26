"""
One-off manual test for the Watchlist Monitor's SINGLE-SETUP trigger-alert
Google Calendar event (watchlist_monitor/alerts.py's send_calendar_alert),
using FAKE example data -- mirrors test_watchlist_alert_email.py, but for
the Calendar channel instead of email. Written 2026-09-19 right after
finishing the OAuth-as-the-user setup (see claude/build-status.md), to
confirm the cached token actually works end-to-end before flipping
WATCHLIST_MONITOR_ENABLE_CALENDAR=true for real.

Run (from the momentum-screener repo root, with its real .venv activated):
    python test_watchlist_calendar_alert.py

Reads the same .env file as everything else (WATCHLIST_MONITOR_CALENDAR_ID,
WATCHLIST_MONITOR_CALENDAR_AUTH_MODE, WATCHLIST_MONITOR_OAUTH_CLIENT_SECRET,
WATCHLIST_MONITOR_OAUTH_TOKEN_PATH). This does NOT touch any real Watchlist
Monitor state (.watchlist_state/watchlist_state.json) -- it builds a
throwaway, clearly-fake Setup object in memory only. It WILL create one real
event on your actual Google Calendar (titled "TESTX (calendar OAuth test) --
Momentum Ideal Entry Triggered", 30 minutes long, starting now) -- delete it
yourself once you've confirmed it showed up correctly.
"""

from __future__ import annotations

import datetime as dt
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(SCRIPT_DIR / ".env")

from watchlist_monitor.alerts import send_calendar_alert  # noqa: E402
from watchlist_monitor.models import Setup  # noqa: E402
from watchlist_monitor.config import MonitorConfig  # noqa: E402


def _fake_triggered_setup() -> Setup:
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    return Setup(
        setup_id="TESTX__v1__2026-08-01",
        id_basis="first_leg_date",
        ticker="TESTX (calendar OAuth test)",
        scanner_version="v1",
        monitor_status="TRIGGERED",
        setup_score=91.5,
        grade="A",
        ideal_entry=100.00,
        resistance=99.50,
        stop=94.00,
        stop_method="below_higher_low",
        stop_pct=6.0,
        atr=2.0,
        first_leg_date="2026-08-01",
        consolidation_start_date="2026-08-20",
        consolidation_days=12,
        scanner_status_as_of="2026-09-19",
        first_seen_ready_at=now_iso,
        first_seen_ready_trading_day="2026-09-17",
        max_chase_price=103.00,
        last_price=100.75,
        last_checked_at=now_iso,
        intraday_trigger=True,
        trigger_price=100.75,
        triggered_at=now_iso,
        first_observation_already_above_entry=False,
        calendar_alert_sent=False,  # must be False -- send_calendar_alert() checks this flag
    )


def main() -> int:
    cfg = MonitorConfig()

    if cfg.calendar_auth_mode != "oauth_user":
        print(f"WATCHLIST_MONITOR_CALENDAR_AUTH_MODE is '{cfg.calendar_auth_mode}', expected 'oauth_user'. "
              "Set it in .env before running this test.")
        return 1
    if not cfg.calendar_id:
        print("WATCHLIST_MONITOR_CALENDAR_ID is not set in .env.")
        return 1

    setup = _fake_triggered_setup()
    print(f"Creating a TEST calendar event (fake ticker: {setup.ticker}) "
          f"on calendar '{cfg.calendar_id}' via OAuth-as-you ...")
    sent, msg, event_id = send_calendar_alert(
        setup, "v1-TEST", cfg.calendar_id,
        SCRIPT_DIR / "adam-service-account.json",  # unused in oauth_user mode, but the param is required
        cfg.calendar_reminder_minutes, dry_run=False, auth_mode=cfg.calendar_auth_mode,
        oauth_client_secret_path=cfg.oauth_client_secret_path,
        oauth_token_path=cfg.oauth_token_path,
    )
    print(("SUCCESS: " if sent else "FAILED: ") + msg)
    if event_id:
        print(f"Event ID: {event_id} (delete it from your Google Calendar once confirmed)")
    return 0 if sent else 1


if __name__ == "__main__":
    raise SystemExit(main())
