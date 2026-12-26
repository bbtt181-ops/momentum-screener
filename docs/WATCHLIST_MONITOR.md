# Watchlist Monitor

An additive monitoring layer on top of the existing Momentum First-Leg Breakout Screener. It watches READY setups the scanner already found, detects when price reaches/crosses the scanner's own Ideal Entry, and sends an email + Calendar alert on the *first* valid trigger — without ever redesigning the Scanner's own First Leg / VCP / Higher Low / Resistance / Ideal Entry / Stop / Setup Score logic.

For the full baseline investigation, exact files touched, and test results, see `WATCHLIST_MONITOR_IMPLEMENTATION_REPORT.md`.

## Purpose

The dashboard's "Watchlist (READY)" tab and `notify.py`'s reached-entry email are both **stateless** — they're recomputed fresh from whatever the last scan found, with no memory of what happened yesterday. That means:
- A ticker sitting above Ideal Entry for three days in a row generates three separate "reached entry" emails.
- There's no record of *when* a setup first became READY, whether it ever triggered, or what happened to it afterward.

The Watchlist Monitor fixes both by giving each READY setup a stable identity and a persisted lifecycle.

## Architecture

```
Momentum Scanner (unchanged)
        |
        v
scan_cache.py's last_scan.pkl   <-- Monitor only READS this; never triggers a new scan
        |
        v
watchlist_monitor/run_monitor.py
        |
        +-- ingest new READY setups (models.make_setup_id)
        +-- refresh scanner-owned fields (ideal_entry/stop/score/atr) on tracked setups
        +-- fetch live quotes (watchlist_monitor/quotes.py -> the SAME provider the scanner uses)
        +-- evaluate price transitions (lifecycle.evaluate_price)
        +-- EOD confirmation, once per day (lifecycle.evaluate_eod)
        +-- expiration check (lifecycle.evaluate_expiration)
        +-- send alerts on a fresh trigger (alerts.py)
        +-- archive terminal setups (state_store.py)
        |
        v
.watchlist_state/watchlist_state.json   (active)
.watchlist_state/watchlist_archive.jsonl (terminal, append-only, never deleted)
```

It does not import anything from `patterns/` or `scoring/` — it only reads values already computed and attached to each scan result dict.

## Lifecycle / state machine

```
READY --(price crosses Ideal Entry, price <= Maximum Chase)--> TRIGGERED
READY --(price crosses Ideal Entry, price >  Maximum Chase)--> EXTENDED   [terminal]
READY --(price <= scanner Stop)--------------------------------> INVALIDATED [terminal]
READY --(scanner marks consolidation invalidated / REJECTED)---> INVALIDATED [terminal]
READY --(N trading sessions elapse with no trigger)------------> EXPIRED  [terminal]

TRIGGERED --(price falls back through scanner Stop)-------------> INVALIDATED [terminal]
TRIGGERED --(EOD: scanner status REJECTED / invalidated)--------> INVALIDATED [terminal]
TRIGGERED --(fresh EOD scan + scanner status BREAKOUT)------------> CONFIRMED -> archived
TRIGGERED --(EOD: anything else)---------------------------------> stays TRIGGERED, eod_status=EOD_REJECTED

any terminal state --(archive_terminal)--> removed from active state, appended to archive (once, idempotent)
```

`TRIGGERED` has two informational sub-fields: `intraday_trigger` and `eod_status`. A fresh EOD `BREAKOUT` sets `eod_status=EOD_CONFIRMED`; once all enabled trigger-alert channels are durably marked sent, the setup transitions to terminal `CONFIRMED` and is archived out of the active entry-monitoring queue. If an enabled alert channel failed, the setup remains active solely so that channel can retry on the next monitor run.

## Setup ID

```
setup_id = f"{ticker}__{scanner_version}__{anchor}"
```

`anchor` is the scanner's own First Leg date for that setup (falling back to consolidation start date, then scan date, if First Leg date is missing — see `models.make_setup_id` and the implementation report for why). This is what lets the same ticker have two genuinely different tracked setups over time (an old trend vs. a fresh one), while the *same* underlying setup keeps the *same* ID across every daily scan.

## Alerts

### Email
Plain SMTP (Gmail), same credentials as the existing scanner emails:
```
GMAIL_SENDER_ADDRESS=youraccount@gmail.com
GMAIL_APP_PASSWORD=xxxx xxxx xxxx xxxx
ALERT_RECIPIENT_ADDRESS=where-alerts-should-go@example.com
```
Sent once, on the first `READY -> TRIGGERED` transition, gated by a persisted `email_alert_sent` flag on the setup record — re-running the Monitor can never send it twice.

### Google Calendar setup

**Two switchable modes** (`WATCHLIST_MONITOR_CALENDAR_AUTH_MODE`):

#### Option A — `service_account` (default; reuses existing infrastructure)
1. Enable "Google Calendar API" in the same GCP project as your existing `adam-service-account.json` (Cloud Console -> APIs & Services -> Library).
2. Share a calendar **you already view** (your primary calendar, or a secondary one already in "My calendars") with the service account's email (found inside the JSON key), permission **"Make changes to events"**.
3. Copy that calendar's ID into `.env`: `WATCHLIST_MONITOR_CALENDAR_ID=your-calendar-id`.

**Known limitation, documented rather than hidden:** reminder/push-notification delivery for events a service account creates on a calendar shared with it is not guaranteed to behave identically to an event you create yourself, especially on mobile. Test a real trigger before relying on it. See the implementation report section 17 for the full explanation.

#### Option B — `oauth_user` (recommended for production)
Authenticates as **you**, so every event is indistinguishable from one you created by hand — no reminder-reliability caveat.

1. In Google Cloud Console, create an OAuth 2.0 Client ID of type **Desktop app**, download its JSON.
2. `.env`: `WATCHLIST_MONITOR_OAUTH_CLIENT_SECRET=/path/to/that.json`
3. Run once, interactively, on a machine with a browser:
   ```
   python -m watchlist_monitor.authorize_google_calendar
   ```
4. `.env`: `WATCHLIST_MONITOR_CALENDAR_AUTH_MODE=oauth_user` and `WATCHLIST_MONITOR_CALENDAR_ID=primary`.

After that one-time step, no further browser interaction is ever needed — the cached token silently refreshes.

If `WATCHLIST_MONITOR_CALENDAR_ID` is empty, Calendar alerts are skipped and logged — never silently redirected to a default calendar.

## Configuration (all via `.env`, all optional — sensible defaults shown)

```
WATCHLIST_MONITOR_DRY_RUN=true                      # MUST be explicitly set to false to go live
WATCHLIST_MONITOR_ENABLE_EMAIL=true
WATCHLIST_MONITOR_ENABLE_CALENDAR=true
WATCHLIST_MONITOR_MAX_CHASE_ATR_MULTIPLIER=          # blank = reuse the scanner's own max_extension_atr
WATCHLIST_MONITOR_MAX_READY_DAYS=20                  # trading sessions, not calendar days
WATCHLIST_MONITOR_EOD_WINDOW_MINUTES=15
WATCHLIST_MONITOR_STATE_DIR=.watchlist_state
WATCHLIST_MONITOR_CALENDAR_ID=
WATCHLIST_MONITOR_CALENDAR_REMINDER_MIN=10
WATCHLIST_MONITOR_CALENDAR_AUTH_MODE=service_account  # or oauth_user
WATCHLIST_MONITOR_OAUTH_CLIENT_SECRET=
WATCHLIST_MONITOR_OAUTH_TOKEN_PATH=.watchlist_state/calendar_oauth_token.json
WATCHLIST_MONITOR_LOCK_PATH=.watchlist_state/monitor.lock
WATCHLIST_MONITOR_LOCK_STALE_SECONDS=900
```

## Scheduling

Two conceptual modes, auto-detected from the current time in `America/New_York` (never the host machine's local timezone):

- **Intraday** (during market hours): fetches live quotes, evaluates triggers/extension/invalidation.
- **EOD** (last `WATCHLIST_MONITOR_EOD_WINDOW_MINUTES` minutes before the close): everything Intraday does, plus the once-per-day EOD confirmation pass.
- Outside market hours: `sync_only` — still ingests new READY setups and checks expiration, but does not fetch quotes.

Run manually:
```
python -m watchlist_monitor.run_monitor                  # auto-detect mode
python -m watchlist_monitor.run_monitor --mode intraday
python -m watchlist_monitor.run_monitor --mode eod
python -m watchlist_monitor.run_monitor --dry-run          # force dry run for this invocation
```

**Not yet registered as a Scheduled Task by this delivery.** Suggested cadence once you're ready: every 10-15 minutes during market hours via the same `schtasks`-based approach already used for `MomentumScreenerDailyScan`/`MomentumScreenerWatchdog` (see the main `README.md`'s existing sections for the pattern) — point it at:
```
python -m watchlist_monitor.run_monitor
```

## How to enable DRY RUN
It's the default. To force it explicitly for one run regardless of `.env`: `python -m watchlist_monitor.run_monitor --dry-run`.

## How to disable alerts
`.env`: `WATCHLIST_MONITOR_ENABLE_EMAIL=false` and/or `WATCHLIST_MONITOR_ENABLE_CALENDAR=false`. Transitions still happen and are still logged; only the send is skipped.

## How to inspect logs
Plain text at `.watchlist_state/monitor_run.log` (path follows `WATCHLIST_MONITOR_STATE_DIR`), same format as the existing `daily_scan.log`.

## How to identify triggered setups
```
python -c "
from watchlist_monitor.state_store import StateStore
from watchlist_monitor.config import MonitorConfig
store = StateStore(MonitorConfig().state_dir)
for sid, s in store.load_active().items():
    if s.monitor_status == 'TRIGGERED':
        print(sid, s.ticker, s.trigger_price, s.triggered_at)
"
```

## How to inspect Calendar Event IDs
Same active-state file, `calendar_event_id` field on each setup record (also present in the archive once terminal).

## How to disable the Monitor trigger
If you register it as a Windows Scheduled Task, use `schtasks /change /tn "<task name>" /disable` (same pattern as the existing scanner tasks), or simply stop invoking `run_monitor.py` — it has no other side effects when not run.

## How to recover from failure
The Monitor is designed so a bad run never corrupts state: `StateStore` writes atomically, quote failures never invalidate a setup, and alert failures never block a state transition (an alert that fails to send is just logged and left with its `*_alert_sent` flag still `False`, so the *next* run will retry it). If `watchlist_state.json` is missing, the Monitor starts with no persisted setups. If an existing state file is corrupt, the Monitor now **fails closed**: it attempts a timestamped backup, aborts that cycle before sending alerts or writing new state, and logs an operator-visible corruption error. This preserves alert-idempotency flags and prevents accidental duplicate alerts.

## How to archive manually if necessary
```python
from watchlist_monitor.state_store import StateStore
from watchlist_monitor.config import MonitorConfig
store = StateStore(MonitorConfig().state_dir)
active = store.load_active()
setup = active["THE_SETUP_ID"]
setup.monitor_status = "ARCHIVED"
setup.terminal_reason = "MANUALLY_CLOSED"
store.archive(setup)
del active["THE_SETUP_ID"]
store.save_active(active)
```

## Testing

```
pip install -r requirements.txt
python -m pytest watchlist_monitor/tests/ -v
```

35 tests, all synthetic/mocked (no network, no real credentials) — see `WATCHLIST_MONITOR_IMPLEMENTATION_REPORT.md` section 18 for the full breakdown.

## Known limitations

See `WATCHLIST_MONITOR_IMPLEMENTATION_REPORT.md` section 19 for the complete list (market holidays, `scan_cache.py`'s machine-local pickle, Calendar reminder reliability under the service-account mode, and more).


## Production hardening added in final review

- **Alert retry:** every active `TRIGGERED` setup retries only the enabled alert channels whose persisted `*_alert_sent` flag is still false. Channels already successful are never resent.
- **Fresh EOD cache required:** EOD confirmation is blocked unless the cached scanner output belongs to the current `America/New_York` trading date and is no older than `WATCHLIST_MONITOR_MAX_EOD_SCAN_AGE_MINUTES` (default 20 minutes). A stale cache logs `STALE_SCAN_FOR_EOD` and preserves the setup unchanged. Because legacy `scan_time` values are naive datetimes, the Monitor uses the cache file modification timestamp as the trustworthy absolute time in that case.
- **Calendar RFC3339:** Google Calendar payloads use a single UTC designator (`...Z`), never the invalid `+00:00Z` combination.
- **Confirmed lifecycle:** a fresh EOD scanner `BREAKOUT` is not left in the active entry queue forever. After all enabled trigger-alert channels are durably successful (or disabled), it becomes terminal `CONFIRMED` with `terminal_reason=EOD_CONFIRMED` and is archived.
- **State corruption:** an existing corrupt active-state file aborts the cycle rather than being treated as empty.
- **Invalidation reason:** the Monitor preserves the pre-transition state so it correctly records whether invalidation happened before or after a trigger.


## Using the cloud daily scan

The daily scan runs in GitHub Actions, so the PC's `.cache/last_scan.pkl`
no longer updates. After each scan the workflow uploads a slim copy
(`monitor_export.py`, artifact `monitor-scan`, kept 5 days), and the
Monitor downloads the newest one at most every 30 minutes
(`watchlist_monitor/cloud_scan.py`). It uses that copy whenever it is newer
than the local cache.

Turn it on in `.env`:

```
WATCHLIST_MONITOR_CLOUD_SCAN=true
```

The download uses the GitHub credential git already has on the PC
(`git credential fill`), so nothing new is stored. If HTTPS goes through an
antivirus that re-signs certificates, point `WATCHLIST_MONITOR_CA_BUNDLE`
(or `HTTPLIB2_CA_CERTS`) at a bundle that includes its root. Any failure is
logged in `monitor_run.log` and the Monitor keeps using the scan it has.

The cloud scan runs at about 21:00 Israel time (14:00 New York), before the
close, so EOD confirmation in the 15:45-16:00 window may report
`STALE_SCAN_FOR_EOD` when the scan is older than
`WATCHLIST_MONITOR_MAX_EOD_SCAN_AGE_MINUTES`; setups are kept, not dropped.