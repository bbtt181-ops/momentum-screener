"""
OAuth-as-the-user Calendar credentials -- the RECOMMENDED production
option (see docs/WATCHLIST_MONITOR.md "Google Calendar setup" for the
full comparison against the service-account approach in alerts.py).

Why this exists: a service account writing to a calendar the user shared
with it works, but Google Calendar's reminder/notification delivery
(especially mobile push) is documented to behave less predictably for
events created by a service account on a shared calendar than for events
a user's own account creates on their own primary calendar. This module
avoids that uncertainty entirely by authenticating as the user's OWN
Google account, so every event this Monitor creates is indistinguishable
-- to Calendar's notification system -- from an event the user created by
hand.

One-time setup (see docs/WATCHLIST_MONITOR.md for the full walkthrough):
  1. In Google Cloud Console (same or a different project -- your choice),
     create an OAuth 2.0 Client ID of type "Desktop app" and download its
     JSON as `oauth_client_secret.json` next to this repo (path
     configurable via WATCHLIST_MONITOR_OAUTH_CLIENT_SECRET).
  2. Run `python -m watchlist_monitor.authorize_google_calendar` once,
     on a machine with a browser. It opens a Google consent screen; after
     you approve, a refresh token is cached to
     .watchlist_state/calendar_oauth_token.json (git-ignored -- treat it
     like a password).
  3. Set WATCHLIST_MONITOR_CALENDAR_AUTH_MODE=oauth_user and
     WATCHLIST_MONITOR_CALENDAR_ID=primary (or any calendar ID you own)
     in .env.

After that one-time step, run_monitor.py needs no further interaction --
the cached refresh token is used to silently mint new access tokens
forever (until you revoke access in your Google Account settings).
"""

from __future__ import annotations

from pathlib import Path

SCOPES = ["https://www.googleapis.com/auth/calendar"]


def load_or_refresh_credentials(client_secret_path: str, token_path: str):
    """
    Returns a valid Credentials object, refreshing silently if possible.
    Raises RuntimeError with an actionable message if the one-time
    `authorize_google_calendar` step has never been completed -- this
    function deliberately never opens a browser itself (that only
    happens in the explicit, human-run authorize script), so a scheduled/
    unattended Monitor run can never hang waiting for interactive login.
    """
    from google.auth.transport.requests import Request
    from google.oauth2.credentials import Credentials

    token_file = Path(token_path)
    if not token_file.exists():
        raise RuntimeError(
            f"No cached OAuth token at {token_path}. Run "
            "`python -m watchlist_monitor.authorize_google_calendar` once, "
            "interactively, to complete the one-time Google consent step -- "
            "see docs/WATCHLIST_MONITOR.md 'Google Calendar setup'."
        )

    creds = Credentials.from_authorized_user_file(str(token_file), SCOPES)
    if creds and creds.expired and creds.refresh_token:
        creds.refresh(Request())
        token_file.write_text(creds.to_json(), encoding="utf-8")
    if not creds or not creds.valid:
        raise RuntimeError(
            f"Cached OAuth token at {token_path} is invalid/expired and could not be "
            "silently refreshed. Re-run `python -m watchlist_monitor.authorize_google_calendar`."
        )
    return creds
