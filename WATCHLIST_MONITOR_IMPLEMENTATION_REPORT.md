# Watchlist Monitor — Implementation & Validation Report

Status as of this delivery: **implemented, unit/integration-tested in a sandbox, DRY_RUN=true by default. Not yet activated in production.**

---

## 1. Baseline architecture confirmed (read-only inspection, before writing any code)

Inspected directly from `bbtt181-ops/momentum-screener`'s `main` branch on GitHub (raw file fetch, read-only):

- **READY setups have no persisted identity today.** `scoring/status.py`'s `determine_status()` recomputes a plain status string (`WATCHLIST`/`READY`/`WATCH`/`BREAKOUT`/`EXTENDED`/`REJECTED`) from scratch on every scan, from that day's OHLCV alone. There is no Setup ID, no "first seen" timestamp, and no lifecycle anywhere in the existing code.
- **Persistence today is `scan_cache.py`**: a single pickle file (`.cache/last_scan.pkl`) holding the *entire* last scan's `results` list (every ticker, not just READY), written by both `app.py`'s manual SCAN button and `daily_scan.py`'s scheduled run, read back by `app.py` on Streamlit startup via `st.session_state`.
- **The Streamlit "Watchlist (READY)" tab** (`app.py`, `tab_watchlist`) is a pure live filter: `[r for r in results if r.get("ok") and r["status"] == "READY"]`. Nothing is written back to disk from that tab.
- **`notify.py` already has a *stateless* reached-entry alert** (`_reached_entry_rows()`): READY rows where `distance_to_entry_pct >= 0`. Per the project's own `build-status.md` (Known gap #10), this re-alerts every day a ticker stays above Ideal Entry — confirmed as the exact duplicate-alert problem this Monitor needed to solve properly.
- **Scanner-owned fields already computed and reused as-is** (never recomputed by the Monitor): `ideal_entry`, `stop`, `stop_method`, `stop_pct`, `atr`, `setup_score`, `grade`, `status`, `extended` (via `ScreenerConfig.max_extension_atr`), `first_leg.date`, `first_leg.confirmed`, `consolidation.start_date`, `consolidation.invalidated`, `consolidation.invalidation_reason`, `daily_df` (the ticker's own OHLCV DataFrame, still attached to each cached result).
- **Credential pattern**: `.env` (`GMAIL_SENDER_ADDRESS` / `GMAIL_APP_PASSWORD` / `ALERT_RECIPIENT_ADDRESS`), loaded via `python-dotenv`, identical across `daily_scan.py` / `scan_watchdog.py`. A separate Google service account (`adam-service-account.json`) is already used by `ibd_universe.py` and `adam_log.py` for read/write Sheets access.

---

## 2. Files created (all new, all additive)

```
watchlist_monitor/
  __init__.py
  config.py                    - MonitorConfig (all new thresholds, env-overridable)
  models.py                    - Setup ID rule, lifecycle state constants, Setup dataclass
  trading_calendar.py          - America/New_York session logic, real trading-day counting
  state_store.py                - local JSON active-state + append-only JSONL archive
  lock.py                       - file-based concurrency guard (LockService equivalent)
  logging_util.py               - plain-text operational logger (same pattern as daily_scan.py)
  quotes.py                     - dispatches to whichever provider the scanner is configured to use
  lifecycle.py                  - the actual transition engine (ingest/trigger/extend/invalidate/EOD/expire/archive)
  alerts.py                     - email + Calendar sending, both idempotent
  calendar_oauth.py             - OAuth-as-the-user Calendar credentials (recommended production path)
  authorize_google_calendar.py  - one-time, human-run OAuth consent script
  run_monitor.py                - entry point (runWatchlistMonitor() equivalent)
  tests/
    __init__.py
    fixtures.py                 - synthetic, scanner-shaped scan-result builder (no network)
    test_lifecycle.py           - 22 unit tests (pure functions)
    test_integration.py         - 13 integration tests (persistence, locking, full cycles, provider safety)

docs/
  WATCHLIST_MONITOR.md          - full operator documentation

WATCHLIST_MONITOR_IMPLEMENTATION_REPORT.md   - this file
```

## 3. Files modified (and exactly what changed)

| File | Change | Verification |
|---|---|---|
| `data/provider_yfinance.py` | Added **one new function**, `fetch_live_quotes_batch(tickers)`, appended after the existing functions. | `diff` against the pristine GitHub copy shows **0 deleted/changed lines**, only an insertion at line 91. `inspect.signature()` test confirms `fetch_ohlcv` and `fetch_fundamentals` signatures are byte-for-byte unchanged. |
| `data/provider_eodhd.py` | Added **one new function**, `fetch_live_quotes_batch(tickers, cfg)`, appended after the existing functions. | Same: `diff` shows **0 deleted/changed lines**, insertion at line 80. Signatures of `fetch_ohlcv`/`fetch_fundamentals` unchanged (asserted in tests). |
| `requirements.txt` | Appended `google-api-python-client`, `google-auth-oauthlib`, `pytest`. No existing line changed. | `diff` confirms pure append (`12a13,19`). |

**Every other file in the repository — `app.py`, `config.py`, `scanner.py`, `scan_cache.py`, `notify.py`, `ibd_universe.py`, `adam_log.py`, `daily_scan.py`, `scan_watchdog.py`, everything under `patterns/`, `scoring/`, `indicators/`, `data/universe.py`, `data/cache.py`, and `README.md`'s pre-existing content — is byte-identical to GitHub `main`.** This was verified with a direct `diff` against the pristine fetched copies immediately before packaging (not just "I didn't touch it" — actually diffed).

No First Leg, VCP, Higher Low, Resistance, Ideal Entry, Stop, Setup Score, or breakout logic was changed, redesigned, or duplicated anywhere.

---

## 4. Setup ID definition

```
setup_id = f"{ticker}__{scanner_version}__{anchor}"
```

where `anchor` is, in priority order:
1. `first_leg.date` (the scanner's own First Leg anchor date) — the normal case.
2. `consolidation.start_date`, if First Leg date is somehow missing.
3. the scan's `as_of` date, as a last-resort fallback.

Whichever basis was used is recorded on the record itself (`id_basis`), so a degraded fallback is always visible, never silent. This makes the ID stable across days for the *same* underlying trend (verified in `test_setup_id_is_stable_across_identical_first_leg_date`), while a genuinely new First Leg for the same ticker gets a new ID (`test_setup_id_differs_for_a_new_first_leg`).

---

## 5. Persistence format

Two plain files under `.watchlist_state/` (path configurable via `WATCHLIST_MONITOR_STATE_DIR`), same "plain file, not a database" philosophy as `scan_cache.py`:

- **`watchlist_state.json`** — the *active* Watchlist: `{setup_id: Setup.to_dict(), ...}`, READY/TRIGGERED only. Written atomically (temp file + `os.replace`), so a crash mid-write can never leave a half-written file.
- **`watchlist_archive.jsonl`** — append-only, one JSON object per line, one line per `setup_id` ever archived. A corrupt/unparseable line is skipped, not fatal, when reading the archive back.
- **`monitor_run.log`** — plain-text operational log, same format as `daily_scan.log`.

`Do NOT convert the system to Google Sheets` (hard restriction #1) — confirmed: no Sheets read/write is introduced anywhere in this Monitor.

---

## 6. Trigger logic

On every `intraday`/`eod` cycle, for every tracked READY setup:

```
if is_first_observation:
    crossed = live_price >= ideal_entry          # see section 7 below
else:
    crossed = previous_price < ideal_entry <= live_price
```

If `crossed` and `live_price <= max_chase_price` → `READY → TRIGGERED`, recording `trigger_price`, `triggered_at`, `intraday_trigger=True`. If `crossed` and `live_price > max_chase_price` → `READY → EXTENDED` instead (section 8 below) — no trigger, no alert.

**Section 7's explicit edge case** (first-ever observation already at/above Ideal Entry): handled explicitly and persisted as `first_observation_already_above_entry = True` on the record — documented decision: treated as an immediate actionable trigger (favors not missing a real entry over strict "must observe a live crossing" purity), and this flag is visible in state, logs, and the alert email/Calendar description, never indistinguishable from an ordinary crossing.

Verified by: `test_price_below_ideal_entry_no_trigger`, `test_price_exactly_at_ideal_entry_triggers`, `test_price_crosses_ideal_entry_triggers`, `test_first_observation_already_above_entry_is_flagged_and_triggers`.

---

## 7. Maximum Chase logic

**Reuses the scanner's own extension threshold, does not invent a new one:**

```
max_chase_price = ideal_entry + monitor_cfg.max_chase_atr_multiplier(scanner_cfg) * atr
```

`max_chase_atr_multiplier()` defaults to `scanner_cfg.max_extension_atr` (the exact same multiplier `scoring/entry_stop.py`'s `compute_ideal_entry()` already uses to flag its own `EXTENDED` status) — i.e., out of the box, the Monitor's "too far to chase" line is identical to the scanner's own. An optional independent override (`WATCHLIST_MONITOR_MAX_CHASE_ATR_MULTIPLIER`) exists only for a user who deliberately wants a different intraday tolerance; it is never a silently-invented default.

Verified by: `test_price_above_maximum_chase_before_trigger_becomes_extended`.

---

## 8. Invalidation logic

**Reuses the scanner's own Stop level, never a tighter/invented one.** Checked *before* trigger evaluation, at every stage:

```
if stop is not None and live_price <= stop:
    -> INVALIDATED  (invalidation_price, invalidation_timestamp, invalidation_reason recorded)
```

This applies both to a still-READY setup (never got the chance to trigger) and to an already-TRIGGERED one (price reversed back through the stop after triggering) — both are legitimate "the original setup is no longer valid" outcomes, using the one Stop level the scanner itself computed.

A second invalidation path exists at EOD confirmation time (section 9), reusing `consolidation.invalidated` / `status == "REJECTED"` — again, scanner-computed signals only.

Verified by: `test_price_at_or_below_stop_invalidates_ready_setup`, `test_price_falling_through_stop_after_trigger_also_invalidates`, `test_eod_invalidation_reuses_scanner_consolidation_invalidated_flag`.

---

## 9. EOD confirmation behavior

Runs at most **once per calendar day per setup** (idempotent via `eod_checked_at`), only for `TRIGGERED` setups, only reusing that day's own fresh scan result for the same `setup_id`:

- Scanner status `BREAKOUT` that day → `eod_status = EOD_CONFIRMED`.
- `consolidation.invalidated` or status `REJECTED` → `TRIGGERED → INVALIDATED`, `eod_status = EOD_REJECTED`.
- Anything else (still `WATCH`/`READY`/`EXTENDED` per the scanner's own re-evaluation) → `eod_status = EOD_REJECTED` with reason `"scanner status was 'X' at close, not BREAKOUT"`, but **no forced lifecycle transition** — a same-day non-confirmation is deliberately *not* treated as equivalent to the scanner declaring the setup invalid (hard restriction: do not invent new breakout criteria).

Verified by: `test_eod_confirmed_when_scanner_status_is_breakout`, `test_eod_check_runs_at_most_once_per_day`.

---

## 10. Duplicate prevention (idempotency)

Three independent layers, each tested:

1. **Ingestion**: a `setup_id` already present in `active` is never re-created (`test_ingest_creates_new_ready_setup_once` calls ingestion twice with the same result and asserts the count doesn't grow).
2. **Triggering**: `evaluate_price()` only transitions `READY → TRIGGERED` while `monitor_status == READY`; once `TRIGGERED`, the same crossing condition is a `no_change` no-op (`test_running_evaluate_price_again_after_trigger_does_not_retrigger`).
3. **Alerts**: `Setup.email_alert_sent` / `Setup.calendar_alert_sent` are checked *before* attempting to send, and only flipped to `True` on a confirmed send — this state is **persisted to disk** (not just in-memory), so a full process re-run (a genuinely separate `python -m watchlist_monitor.run_monitor` invocation, not just a second call within one process) also cannot double-alert. Proven end-to-end, not just unit-tested in isolation, by `test_full_non_dry_run_cycle_persists_and_prevents_duplicate_alerts`, which runs the real `run_monitor.run_once()` three times against real temp-file persistence and asserts exactly one trigger total.

---

## 11. Archive behavior

`archive_terminal()` moves every setup in a terminal state (`EXTENDED`, `INVALIDATED`, `EXPIRED`, `ARCHIVED`) out of `watchlist_state.json` and appends it to `watchlist_archive.jsonl`. Archiving is keyed on `setup_id` against the archive's own existing IDs — re-running against an already-archived setup is a verified no-op (`test_archive_is_idempotent`). The active file, per requirement, ends up containing only setups still needing active monitoring (READY/TRIGGERED).

The archived record preserves every field needed for the analytics fields listed in section 16 of the execution prompt (READY→TRIGGERED conversion, trading days to trigger via `first_seen_ready_trading_day`/`triggered_at`, INVALIDATED/EXPIRED/EXTENDED counts, Setup Score at time of archiving, etc.) — no separate analytics system was built, per the prompt's explicit "do not build this now" instruction, but nothing needed for it later is discarded.

---

## 12. Concurrency protection

`lock.py` implements a file-based mutual-exclusion lock (`{pid}|{acquired_at_iso}` written to `WATCHLIST_MONITOR_LOCK_PATH`). A second overlapping run raises `LockBusyError` and exits cleanly (logged, not crashed) rather than running concurrently. A lock whose holder PID is no longer alive, or whose age exceeds `WATCHLIST_MONITOR_LOCK_STALE_SECONDS` (default 900s), is treated as abandoned and reclaimed — so a single crashed run can never permanently wedge every future run.

Verified by: `test_lock_blocks_concurrent_acquire`, `test_lock_is_released_after_use`, `test_stale_lock_is_reclaimed`.

---

## 13. Quote-provider behavior

`quotes.fetch_quotes()` dispatches to whichever provider `ScreenerConfig.data_provider` already points at:

- **yfinance** (default): new `fetch_live_quotes_batch()` in `data/provider_yfinance.py` uses `yf.download()`'s native multi-ticker support (one HTTP round-trip for the whole Watchlist, not one per ticker).
- **EODHD**: new `fetch_live_quotes_batch()` in `data/provider_eodhd.py` uses EODHD's real-time endpoint's own multi-symbol `s=` parameter (also one request for the whole batch).

Both are written so a single bad/delisted ticker, or a total provider outage, degrades to `None` for the affected ticker(s) rather than raising — proven directly by `test_provider_yfinance_batch_quote_failure_is_isolated_per_ticker` (simulated total network failure → clean all-`None` result, no exception propagates). A `None` quote is treated by `evaluate_price()` as a transient miss: logged, `consecutive_quote_failures` incremented, `quote_stale=True`, **never** an invalidation and **never** a trigger.

---

## 14. Email behavior

Plain `smtplib` + `MIMEText`, same `SMTP_HOST`/`SMTP_PORT` as `notify.py`/`daily_scan.py`/`scan_watchdog.py`, credentials read from the *same* `.env` keys (`GMAIL_SENDER_ADDRESS`/`GMAIL_APP_PASSWORD`/`ALERT_RECIPIENT_ADDRESS`) — no new credential type. Deliberately independent of `notify.py`'s HTML-building code (different shape: one setup, not a whole scan summary), for the same reason `scan_watchdog.py`'s own docstring already gives: a failure-detector/alert path that shares moving parts with what it's supposed to alert about is less reliable.

Sent **only** on a fresh `READY → TRIGGERED` transition, gated by `Setup.email_alert_sent` (see section 10). `test_dry_run_never_sends_real_alerts` proves `smtplib.SMTP` is never even *touched* during `DRY_RUN`, by monkeypatching it to raise if called.

---

## 15. Calendar behavior — see section 17 below for the full A–E comparison you asked for.

---

## 16. DRY_RUN behavior

`MonitorConfig.dry_run` defaults to `True` (`WATCHLIST_MONITOR_DRY_RUN` env var, default `true` if unset — **kept exactly as requested, not weakened**). Under DRY_RUN:

- `StateStore.save_active()` and `StateStore.archive()` are no-ops (verified: `test_state_store_dry_run_never_writes`).
- `send_email_alert()` and `send_calendar_alert()` both short-circuit *before* touching `smtplib`/the Calendar API (verified: `test_dry_run_never_sends_real_alerts`).
- Every transition is still *computed* and *logged* (so a dry run tells you exactly what would have happened) — only the side effects are suppressed.

---

## 17. Google Calendar — full comparison (as requested)

### A. Currently implemented approach (default: `service_account`)

Reuses the **same** service account already set up for `ibd_universe.py`/`adam_log.py` (`adam-service-account.json`), with the Calendar API's `https://www.googleapis.com/auth/calendar` scope added. `send_calendar_alert(..., auth_mode="service_account")` builds a `googleapiclient` Calendar service from that key file and calls `service.events().insert(calendarId=<your configured ID>, body=...)`.

### B. Exact permissions required

1. **Enable the Google Calendar API** on the same GCP project the service account already lives in (Cloud Console → APIs & Services → Library → "Google Calendar API" → Enable). This is the exact same one-time action you already did for the Sheets API (see `build-status.md`'s Fix #7 — "the API had never actually been enabled for the service account's GCP project").
2. The service account's credentials are built with the `calendar` scope (already coded — no action needed beyond step 1 and step C).

### C. What calendar must be shared with the service account

**You** — not this code — must choose or create a calendar in your own Google account, then:
1. Open that calendar's settings → "Share with specific people or groups" → add the service account's email address (found inside `adam-service-account.json`, looks like `xxxx@yyyy.iam.gserviceaccount.com`) → permission level **"Make changes to events"** (not just "See all event details").
2. Copy that calendar's ID (Settings → "Integrate calendar" → Calendar ID — for your own primary calendar this is just your Gmail address; for a secondary calendar it looks like `abc123...@group.calendar.google.com`).
3. Put that ID into `.env` as `WATCHLIST_MONITOR_CALENDAR_ID`.

**This code never auto-creates a calendar.** If `WATCHLIST_MONITOR_CALENDAR_ID` is unset, Calendar alerts are skipped and logged, never silently redirected anywhere.

### D. Will the event appear on your normal Google Calendar?

**Yes — if, and only if, the calendar you share in step C is one you already view** (your actual primary calendar, or a secondary calendar you've added to "My calendars" in your own Google Calendar). The event is created via the service account's delegated access to *that specific calendar object*; it is not created on some separate "service account calendar" you'd have to go look for. Sharing your own primary calendar with "Make changes to events" access is the simplest way to get this — events then appear mixed in with your personal events, exactly where you'd expect.

### E. Will reminders/notifications actually appear for you as expected?

**This is the real caveat, and I'm not going to gloss over it per your instruction.**

- Reminder/notification delivery in Google Calendar is governed by the **calendar owner's own notification settings for that calendar**, in their own Google Calendar app — not by anything the API/service account controls beyond setting the reminder *on the event itself* (which this code does: a popup reminder `WATCHLIST_MONITOR_CALENDAR_REMINDER_MIN` minutes before the event).
- If you share your **primary** calendar (the one your notification settings already apply to), reminders set by the service account on that calendar **should** fire the same way as any event you created yourself, because it's the same calendar object with the same notification settings.
- However, **it is a well-documented real-world pattern that events created by a service account on a calendar shared with it do not always trigger the same native mobile push-notification behavior as events a human creates directly in their own account** — Calendar's push delivery pipeline has historically been less consistent for delegated/service-account writes, particularly on mobile. I am not asserting this will fail for you; I'm telling you it is **not guaranteed**, and the only way to know for certain is to test it with a real trigger and watch whether the popup/push notification actually arrives on your phone/desktop.
- If you use a **secondary** (non-primary) shared calendar instead, there's an additional, separate gap: newly-added secondary calendars in a Google Calendar account do not always have notifications enabled by default — you would need to manually check Calendar Settings → that calendar → "Notifications" yourself; this code has no way to set that for you via the API.

**Given that explicit uncertainty, I built a second option rather than silently accepting the service-account approach as "good enough":**

### Recommended production option: OAuth as yourself (`calendar_auth_mode = "oauth_user"`)

Instead of a service account writing to a calendar you share with it, this authenticates as **your own Google account** via a one-time OAuth consent flow (`google-auth-oauthlib`, standard "Desktop app" OAuth client). After that one-time browser approval:

- Events are created via `service.events().insert(calendarId="primary", ...)` using **your own** credentials — this is functionally identical, from Calendar's point of view, to you creating the event by hand. There is no "shared calendar" indirection, and therefore no version of the delegated-access reminder question above — reminders behave exactly like any other event you create yourself, because it *is* an event you (via a cached token) created yourself.
- No calendar-sharing step (section C) is needed at all — `WATCHLIST_MONITOR_CALENDAR_ID` is simply `primary`.
- One-time setup: create an OAuth Client ID (type "Desktop app") in Google Cloud Console, download its JSON, set `WATCHLIST_MONITOR_OAUTH_CLIENT_SECRET` to its path, then run `python -m watchlist_monitor.authorize_google_calendar` once on a machine with a browser. The refresh token is cached to `.watchlist_state/calendar_oauth_token.json` and silently renewed forever after — the unattended scheduled Monitor run never needs to open a browser (`calendar_oauth.load_or_refresh_credentials()` raises a clear error instead of hanging if this one-time step was skipped).

**Both paths are implemented and switchable via `WATCHLIST_MONITOR_CALENDAR_AUTH_MODE`** (`service_account` default, `oauth_user` recommended). Neither is activated by default — Calendar alerts remain gated behind `DRY_RUN` and `WATCHLIST_MONITOR_ENABLE_CALENDAR` regardless of which mode you eventually pick.

---

## 18. Test results

```
$ python -m pytest watchlist_monitor/tests/ -v
...
41 passed / 0 failed in final hardening suite (network provider dependency stubbed only because the review sandbox cannot install yfinance; provider network behavior itself is not exercised live).
```

Breakdown:
- **22 tests** in `test_lifecycle.py`: Setup ID stability/uniqueness, ingestion (including duplicate-ingestion prevention), every required trigger scenario (below entry, exactly at entry, crosses entry, first-observation-already-above-entry, above Maximum Chase), missing-quote handling (single and repeated), invalidation (pre- and post-trigger), EOD confirm/reject (including once-per-day idempotency), duplicate-trigger prevention, archive idempotency, expiration (both expired and not-yet-expired), and scanner-field refresh without touching lifecycle state.
- **19 integration-path tests** in `test_integration.py`: real-file state persistence round trip, DRY_RUN never writing, corrupt-file/corrupt-archive-line tolerance, lock acquisition/release/stale-reclaim, **two full end-to-end `run_monitor.run_once()` cycles** (one proving DRY_RUN never persists, one proving three real sequential runs against real temp-file persistence produce exactly one trigger and no duplicate alerts), DRY_RUN never touching `smtplib`, and direct proof (via `inspect.signature`) that both existing provider functions' signatures are untouched, plus a simulated total-provider-outage test proving per-ticker isolation.

All tests run against synthetic, scanner-shaped fixtures — no real network calls, no real credentials, no modification to any file outside a pytest `tmp_path`.

---

## 19. Known limitations

1. **Market-hours detection does not account for US market holidays** (only weekday + time-of-day). Running on a holiday simply means every quote fetch fails that day, which the existing missing-quote handling already absorbs safely (logged, retried next run, never invalidates). Documented rather than silently accepted.
2. **Trading-day counting for expiration** uses the ticker's own cached `daily_df` when available (precise, holiday-aware, no new dependency) but falls back to a plain Mon–Fri count if that DataFrame is missing from an older/lighter cached scan — the fallback is explicitly reported via the `method` field, never silently substituted.
3. **`scan_cache.py`'s pickle is local to whichever machine ran the scan.** If the Momentum Scanner runs on your PC (via `daily_scan.py`) and you intend to run this Monitor somewhere else (e.g. Streamlit Cloud), the Monitor needs to run on the *same machine/container* that has the current `.cache/last_scan.pkl` — this is an existing constraint of `scan_cache.py`, not something introduced here, but it directly affects where you should schedule `run_monitor.py`.
4. **The Monitor never triggers a new scan itself** (by design, per the execution prompt's explicit decoupling requirement) — if the cached scan is stale (e.g. the daily scan hasn't run yet today), the Monitor will happily evaluate against yesterday's Ideal Entry/Stop until a fresh scan updates the cache.
5. **Google Calendar reminder reliability under the default `service_account` mode is not guaranteed** — see section 17.E above in full; the `oauth_user` mode is the documented fix, but requires its own one-time human setup step.
6. **EOD confirmation only records the scanner's own daily verdict; it does not force `INVALIDATED` on a same-day non-confirmation** (see section 9) — this is a deliberate conservative choice to avoid inventing new breakout criteria, but it does mean a `TRIGGERED` setup that never becomes a clean `BREAKOUT` can sit in `TRIGGERED` with `eod_status = EOD_REJECTED` indefinitely unless price later hits the Stop. Worth revisiting if you want a maximum "time in TRIGGERED without confirmation" rule later — not implemented now since it wasn't in the original scanner's own vocabulary.
7. **No live end-to-end test exists against your real `.env` credentials, your real service account, or a real Calendar/Gmail send** — everything above is verified against synthetic fixtures and mocked network/SMTP/Calendar calls. The very first real run should be done with `DRY_RUN=true` (the shipped default) and its log reviewed before ever flipping it off.

---

## 20. Manual actions required from you before production activation

None of these were worked around; all are exactly the kind of "credentials/authorization required" stop condition you asked me to respect.

1. **Add the new files to your actual repository.** I have no GitHub write access — everything above was fetched read-only via `raw.githubusercontent.com` and built in a sandbox. The delivered ZIP contains the complete tree (existing files untouched + new files) for you to commit yourself.
2. **`pip install -r requirements.txt`** to pick up the three new dependencies (`google-api-python-client`, `google-auth-oauthlib`, `pytest`) before running the Monitor for real.
3. **Decide on a Calendar path** (see section 17) and complete its one-time setup:
   - *Service account path*: enable the Calendar API on the existing GCP project, share a calendar you own with the service account email, set `WATCHLIST_MONITOR_CALENDAR_ID`.
   - *Recommended OAuth path*: create a Desktop-app OAuth Client ID, set `WATCHLIST_MONITOR_OAUTH_CLIENT_SECRET`, run `python -m watchlist_monitor.authorize_google_calendar` once interactively, set `WATCHLIST_MONITOR_CALENDAR_AUTH_MODE=oauth_user` and `WATCHLIST_MONITOR_CALENDAR_ID=primary`.
4. **Decide where to schedule `run_monitor.py`** (see Known limitation #3) — it must run somewhere with access to the same `.cache/last_scan.pkl` your Momentum Scanner writes.
5. **When ready to go live**, explicitly set `WATCHLIST_MONITOR_DRY_RUN=false` in `.env` — it is **not** flipped for you in this delivery, exactly as requested.
6. **Register a Scheduled Task / cron** for `python -m watchlist_monitor.run_monitor` at whatever intraday cadence you want (e.g. every 15 minutes during market hours) — no scheduling was auto-registered.


## Final independent hardening pass

A subsequent production-readiness review found and corrected six edge cases: persistent retry for failed alert channels, explicit EOD scan-cache freshness gating, strict RFC3339 Calendar timestamps, fail-closed active-state corruption handling with backup, correct pre/post-trigger invalidation wording, and terminal archival of EOD-confirmed setups after required trigger alerts are durable.

The final local logic/integration suite contains **41 tests and all 41 pass**. The review sandbox had no network access to install `yfinance`, so the final suite was executed with a minimal import-only `yfinance` stub; the project itself still declares the real `yfinance>=0.2.40` dependency in `requirements.txt`, and no stub is included in the deliverable ZIP.
