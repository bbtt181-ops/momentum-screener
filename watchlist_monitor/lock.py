"""
File-based mutual exclusion for the Watchlist Monitor.

There is no Apps Script LockService in a plain Python/cron environment, so
this implements the equivalent with a lock file containing the holder's
PID and acquisition time. A stale lock (holder process no longer running,
or older than `stale_seconds`) is treated as abandoned and reclaimed --
this prevents a single crashed run from permanently blocking every future
run.
"""

from __future__ import annotations

import contextlib
import datetime as dt
import os
from pathlib import Path


class LockBusyError(RuntimeError):
    pass


def _pid_alive(pid: int) -> bool:
    """
    Liveness check only -- must NEVER terminate or otherwise affect the
    target process.

    On POSIX, `os.kill(pid, 0)` is the standard safe idiom: signal 0 sends
    no actual signal, only performs the permission/existence check.

    On Windows, `os.kill(pid, 0)` is NOT a no-op -- CPython's Windows
    implementation of os.kill calls OpenProcess()+TerminateProcess(handle,
    sig), i.e. passing sig=0 there actually attempts to terminate the
    target process (with exit code 0). When the "target" is the calling
    process's own PID (as happens here: a lock file written by this same
    process, read back by a nested acquire() call), a thread calling
    TerminateProcess on itself can deadlock on Windows -- it cannot finish
    unwinding its own stack while the OS is trying to tear the process
    down. This was found and fixed 2026-09-01 after it hung a real pytest
    run (and would have hung the production Monitor's scheduled task the
    same way on its stale-lock check). Use a real Windows liveness query
    instead: OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION) + GetExitCodeProcess,
    which only reads process state and never terminates anything.
    """
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        kernel32 = ctypes.windll.kernel32
        handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
        if not handle:
            # Could not open a handle at all -> most commonly the PID no
            # longer exists. (Access-denied-on-a-live-foreign-process is
            # not the scenario here -- lock holders are always this same
            # user's own scheduled tasks.)
            return False
        try:
            exit_code = ctypes.c_ulong()
            if not kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code)):
                return True  # unknown -> assume alive, safer to wait than to double-run
            return exit_code.value == STILL_ACTIVE
        finally:
            kernel32.CloseHandle(handle)

    try:
        os.kill(pid, 0)
    except OSError:
        return False
    except Exception:  # noqa: BLE001
        return True  # unknown -> assume alive, safer to wait than to double-run
    return True


@contextlib.contextmanager
def acquire(lock_path: str, stale_seconds: int = 900):
    """
    Usage:
        with lock.acquire(cfg.lock_path, cfg.lock_stale_seconds):
            ... run one Monitor cycle ...
    Raises LockBusyError if another live run already holds the lock.
    """
    path = Path(lock_path)
    path.parent.mkdir(parents=True, exist_ok=True)

    if path.exists():
        try:
            content = path.read_text(encoding="utf-8").strip()
            pid_str, _, ts_str = content.partition("|")
            holder_pid = int(pid_str)
            acquired_at = dt.datetime.fromisoformat(ts_str)
            age = (dt.datetime.now(dt.timezone.utc) - acquired_at).total_seconds()
            if _pid_alive(holder_pid) and age < stale_seconds:
                raise LockBusyError(
                    f"Watchlist Monitor lock held by pid={holder_pid}, age={age:.0f}s "
                    f"(< stale threshold {stale_seconds}s) -- skipping this run."
                )
            # else: stale or dead holder -> reclaim below
        except LockBusyError:
            raise
        except Exception:  # noqa: BLE001 - unreadable/corrupt lock file -> treat as reclaimable
            pass

    path.write_text(f"{os.getpid()}|{dt.datetime.now(dt.timezone.utc).isoformat()}", encoding="utf-8")
    try:
        yield
    finally:
        try:
            path.unlink(missing_ok=True)
        except Exception:  # noqa: BLE001 - failing to clean up the lock file must not mask the real run's outcome
            pass
