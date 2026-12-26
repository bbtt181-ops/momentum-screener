"""
One-time, human-run authorization for the OAuth-as-the-user Calendar
option (see calendar_oauth.py's module docstring for the full context).

Run this ONCE, interactively, on a machine with a browser:

    python -m watchlist_monitor.authorize_google_calendar

It will open a Google consent screen asking you to approve Calendar
access for your own Google account. After you approve, a refresh token
is cached locally so every future Monitor run (including unattended
scheduled runs) can mint new access tokens silently, with no further
browser interaction ever required -- until you revoke access yourself in
your Google Account's "Third-party apps & services" settings, or delete
the cached token file.

This script is NEVER imported or called by run_monitor.py itself -- the
Monitor's normal, unattended runs only ever call
calendar_oauth.load_or_refresh_credentials(), which raises a clear error
(rather than trying to open a browser) if this one-time step hasn't been
completed yet.
"""

from __future__ import annotations

import sys
from pathlib import Path

SCRIPT_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SCRIPT_DIR))

from dotenv import load_dotenv  # noqa: E402

load_dotenv(SCRIPT_DIR / ".env")

from .calendar_oauth import SCOPES  # noqa: E402
from .config import MonitorConfig  # noqa: E402


def main() -> int:
    from google_auth_oauthlib.flow import InstalledAppFlow

    cfg = MonitorConfig()
    client_secret_path = cfg.oauth_client_secret_path
    token_path = Path(cfg.oauth_token_path)

    if not client_secret_path:
        print(
            "WATCHLIST_MONITOR_OAUTH_CLIENT_SECRET is not set in .env.\n"
            "See docs/WATCHLIST_MONITOR.md 'Google Calendar setup' -> "
            "'Recommended: OAuth as yourself' for how to create and download "
            "an OAuth Client ID (type: Desktop app) from Google Cloud Console."
        )
        return 1
    if not Path(client_secret_path).exists():
        print(f"OAuth client secret file not found at: {client_secret_path}")
        return 1

    flow = InstalledAppFlow.from_client_secrets_file(client_secret_path, SCOPES)
    print("Opening a browser for Google Calendar authorization...")
    print("If a browser doesn't open automatically, copy the printed URL manually.")
    creds = flow.run_local_server(port=0)

    token_path.parent.mkdir(parents=True, exist_ok=True)
    token_path.write_text(creds.to_json(), encoding="utf-8")
    print(f"Success. Token cached at: {token_path}")
    print("Set WATCHLIST_MONITOR_CALENDAR_AUTH_MODE=oauth_user and "
          "WATCHLIST_MONITOR_CALENDAR_ID=primary (or another calendar you own) in .env.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
