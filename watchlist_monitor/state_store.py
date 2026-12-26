"""
Persistence for the Watchlist Monitor.

Two plain files, next to the project (default `.watchlist_state/`, see
config.MonitorConfig.state_dir) -- deliberately NOT a database and
deliberately NOT Google Sheets (see hard restriction #1 in the execution
prompt: "Do NOT convert the system to Google Sheets"). This mirrors
scan_cache.py's own philosophy: a local file is enough for a single-user
tool, atomic writes prevent half-written state, and a read failure must
never crash the caller.

  watchlist_state.json   - dict of setup_id -> Setup.to_dict(), ACTIVE
                            setups only (READY / TRIGGERED). This is the
                            "active Watchlist" the execution prompt asks
                            for in section 15 ("The active Watchlist
                            should eventually contain only setups that
                            still require active monitoring.").

  watchlist_archive.jsonl - append-only, one JSON object per line, one
                            line per setup_id EVER archived. Idempotent:
                            archiving an already-archived setup_id is a
                            no-op (checked against an in-memory index
                            rebuilt from the file before every write), so
                            re-running the Monitor can never create a
                            duplicate archive row.

  monitor_run.log         - plain-text operational log (see logging.py).
"""

from __future__ import annotations

import json
import os
import shutil
import datetime as dt
from pathlib import Path
from typing import Iterable

from .models import Setup

STATE_FILENAME = "watchlist_state.json"
ARCHIVE_FILENAME = "watchlist_archive.jsonl"


class StateCorruptionError(RuntimeError):
    """Raised when an existing active-state file cannot be trusted.

    Missing state is normal. Corrupt existing state is NOT treated as empty,
    because doing so could erase alert-idempotency flags and cause duplicate alerts.
    """



class StateStore:
    def __init__(self, state_dir: str):
        self.state_dir = Path(state_dir)
        self.state_path = self.state_dir / STATE_FILENAME
        self.archive_path = self.state_dir / ARCHIVE_FILENAME

    # ------------------------------------------------------------------
    # Active state
    # ------------------------------------------------------------------
    def load_active(self) -> dict[str, Setup]:
        """Load active state safely.

        Missing file means the Monitor has no persisted setups yet and returns {}.
        An existing but unreadable/invalid file fails CLOSED: a timestamped backup
        is attempted and StateCorruptionError is raised so the cycle aborts before
        alerts or writes can occur.
        """
        if not self.state_path.exists():
            return {}
        try:
            with open(self.state_path, "r", encoding="utf-8") as f:
                raw = json.load(f)
            if not isinstance(raw, dict):
                raise ValueError("active state root must be a JSON object")
            return {sid: Setup.from_dict(d) for sid, d in raw.items()}
        except Exception as exc:  # noqa: BLE001
            backup_path = None
            try:
                stamp = dt.datetime.now(dt.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
                backup_path = self.state_path.with_name(f"{self.state_path.stem}.corrupt.{stamp}{self.state_path.suffix}.bak")
                shutil.copy2(self.state_path, backup_path)
            except Exception:  # noqa: BLE001 - backup failure does not make unsafe recovery acceptable
                backup_path = None
            suffix = f" Backup: {backup_path}" if backup_path else " Backup could not be created."
            raise StateCorruptionError(
                f"Corrupt Watchlist Monitor state at {self.state_path}; cycle aborted to preserve alert idempotency.{suffix}"
            ) from exc

    def save_active(self, setups: dict[str, Setup], dry_run: bool = False) -> None:
        """
        Atomic write (write to temp file, then os.replace) -- same pattern
        as scan_cache.py, so a crash mid-write never leaves a half-written
        state file. No-ops entirely under dry_run (section 27's explicit
        requirement: dry run must not change production statuses).
        """
        if dry_run:
            return
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            payload = {sid: s.to_dict() for sid, s in setups.items()}
            tmp_path = self.state_path.with_suffix(".json.tmp")
            with open(tmp_path, "w", encoding="utf-8") as f:
                json.dump(payload, f, indent=2, default=str)
            os.replace(tmp_path, self.state_path)
        except Exception:  # noqa: BLE001 - persistence failure must be logged by the caller, not raised
            raise

    # ------------------------------------------------------------------
    # Archive
    # ------------------------------------------------------------------
    def _archived_ids(self) -> set[str]:
        ids: set[str] = set()
        if not self.archive_path.exists():
            return ids
        try:
            with open(self.archive_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        row = json.loads(line)
                        if "setup_id" in row:
                            ids.add(row["setup_id"])
                    except json.JSONDecodeError:
                        continue  # tolerate a single corrupt line rather than failing the whole read
        except Exception:  # noqa: BLE001
            pass
        return ids

    def archive(self, setup: Setup, dry_run: bool = False) -> bool:
        """
        Appends one line for `setup` if (and only if) its setup_id has
        never been archived before. Returns True if a row was written,
        False if it was already archived (idempotent no-op) or dry_run.
        """
        if dry_run:
            return False
        already = self._archived_ids()
        if setup.setup_id in already:
            return False
        try:
            self.state_dir.mkdir(parents=True, exist_ok=True)
            with open(self.archive_path, "a", encoding="utf-8") as f:
                f.write(json.dumps(setup.to_dict(), default=str) + "\n")
            return True
        except Exception:  # noqa: BLE001 - caller logs; archiving failure must not crash the run
            raise

    def read_archive(self) -> list[dict]:
        rows: list[dict] = []
        if not self.archive_path.exists():
            return rows
        try:
            with open(self.archive_path, "r", encoding="utf-8") as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        rows.append(json.loads(line))
                    except json.JSONDecodeError:
                        continue
        except Exception:  # noqa: BLE001
            pass
        return rows
