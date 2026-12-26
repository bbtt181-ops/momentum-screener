"""
One-off manual test for the Watchlist Monitor's SINGLE-SETUP trigger-alert
email (watchlist_monitor/alerts.py), using FAKE example data -- separate
from test_email.py, which tests the daily-scan SUMMARY email
(notify.py) instead. These are two independent code paths by design (see
alerts.py's module docstring), so both need to be tested independently.

Run (from the momentum-screener repo root, with its real .venv activated):
    python test_watchlist_alert_email.py

Reads the same .env file as everything else (GMAIL_SENDER_ADDRESS,
GMAIL_APP_PASSWORD, ALERT_RECIPIENT_ADDRESS). This does NOT touch any real
Watchlist Monitor state (.watchlist_state/) -- it builds a throwaway,
clearly-fake Setup object in memory only. Safe to delete once you've
confirmed the email arrives and looks right (Date before Ticker, Current
Price, Grade, Maximum Chase, and the "not investment advice" disclaimer all
present).
"""

from __future__ import annotations

import datetime as dt
import os
import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(SCRIPT_DIR))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(SCRIPT_DIR / ".env")

from watchlist_monitor.alerts import send_email_alert  # noqa: E402
from watchlist_monitor.models import Setup  # noqa: E402


def _fake_triggered_setup() -> Setup:
    now_iso = dt.datetime.now(dt.timezone.utc).isoformat()
    return Setup(
        setup_id="TESTX__v1__2026-08-01",
        id_basis="first_leg_date",
        ticker="TESTX",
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
        scanner_status_as_of="2026-09-05",
        first_seen_ready_at=now_iso,
        first_seen_ready_trading_day="2026-09-03",
        max_chase_price=103.00,
        last_price=100.75,
        last_checked_at=now_iso,
        intraday_trigger=True,
        trigger_price=100.75,
        triggered_at=now_iso,
        first_observation_already_above_entry=False,
        email_alert_sent=False,  # must be False -- send_email_alert() checks this flag
    )


def main() -> int:
    sender = os.environ.get("GMAIL_SENDER_ADDRESS")
    password = os.environ.get("GMAIL_APP_PASSWORD")
    recipient = os.environ.get("ALERT_RECIPIENT_ADDRESS")

    if not (sender and password and recipient):
        print("ERROR: missing GMAIL_SENDER_ADDRESS / GMAIL_APP_PASSWORD / "
              "ALERT_RECIPIENT_ADDRESS in .env -- see README.")
        return 1

    setup = _fake_triggered_setup()
    print(f"Sending a TEST trigger-alert email (fake ticker: {setup.ticker}) "
          f"from {sender} to {recipient} ...")
    sent, msg = send_email_alert(setup, "v1-TEST", sender, password, recipient, dry_run=False)
    print(("SUCCESS: " if sent else "FAILED: ") + msg)
    return 0 if sent else 1


if __name__ == "__main__":
    raise SystemExit(main())
