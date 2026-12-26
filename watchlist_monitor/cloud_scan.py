"""
Feeds the Monitor the scan that the cloud daily-scan workflow produced.

The daily scan runs in GitHub Actions, so the PC's own .cache/last_scan.pkl
is no longer refreshed. The workflow uploads a slim copy of each scan as the
"monitor-scan" artifact (see monitor_export.py); this module downloads the
newest one into the Monitor's state folder and hands it to run_monitor.py
when it is newer than the local cache.

Enabled with WATCHLIST_MONITOR_CLOUD_SCAN=true in .env. Everything here is
best-effort: any failure (no network, no GitHub credential, API error) is
logged and the Monitor carries on with whatever scan it already has.

Artifact downloads need a GitHub token even for a public repository. The
token is read from git's own credential helper (`git credential fill`,
non-interactive), the same one `git push` uses on this PC, so no extra
secret is stored anywhere.

Settings (.env):
  WATCHLIST_MONITOR_CLOUD_SCAN          true to enable (default false)
  WATCHLIST_MONITOR_CLOUD_REPO          owner/name (default bbtt181-ops/momentum-screener)
  WATCHLIST_MONITOR_CLOUD_CHECK_MINUTES how often to ask GitHub (default 30)
  WATCHLIST_MONITOR_CA_BUNDLE           CA bundle for HTTPS (falls back to HTTPLIB2_CA_CERTS,
                                        then the default store)
"""

from __future__ import annotations

import datetime as dt
import gzip
import io
import json
import os
import subprocess
import zipfile
from pathlib import Path

ARTIFACT_NAME = "monitor-scan"
FILE_NAME = "cloud_scan.json.gz"
META_NAME = "cloud_scan_meta.json"
DEFAULT_REPO = "bbtt181-ops/momentum-screener"


def enabled() -> bool:
    return os.environ.get("WATCHLIST_MONITOR_CLOUD_SCAN", "false").strip().lower() in ("1", "true", "yes")


def _verify():
    return os.environ.get("WATCHLIST_MONITOR_CA_BUNDLE") or os.environ.get("HTTPLIB2_CA_CERTS") or True


def _github_token() -> str | None:
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0", "GCM_INTERACTIVE": "never"}
    try:
        out = subprocess.run(["git", "credential", "fill"], input="protocol=https\nhost=github.com\n\n",
                             capture_output=True, text=True, timeout=30, env=env).stdout
    except Exception:  # noqa: BLE001
        return None
    for line in out.splitlines():
        if line.startswith("password="):
            return line[len("password="):].strip() or None
    return None


def _read_meta(state_dir: str) -> dict:
    try:
        return json.loads((Path(state_dir) / META_NAME).read_text(encoding="utf-8"))
    except Exception:  # noqa: BLE001
        return {}


def _write_meta(state_dir: str, meta: dict) -> None:
    path = Path(state_dir) / META_NAME
    tmp = path.with_suffix(".tmp")
    tmp.write_text(json.dumps(meta, indent=2), encoding="utf-8")
    tmp.replace(path)


def refresh(state_dir: str, logger, now_utc: dt.datetime | None = None) -> None:
    """Download the newest monitor-scan artifact if there is one we don't have yet. Never raises."""
    try:
        _refresh(state_dir, logger, now_utc or dt.datetime.now(dt.timezone.utc))
    except Exception as e:  # noqa: BLE001 - the Monitor must keep running without the cloud copy
        logger.log(f"Cloud scan: refresh failed ({type(e).__name__}: {e}) -- using the scan already on disk.")


def _refresh(state_dir: str, logger, now_utc: dt.datetime) -> None:
    import requests

    meta = _read_meta(state_dir)
    every = int(os.environ.get("WATCHLIST_MONITOR_CLOUD_CHECK_MINUTES", "30"))
    last = meta.get("last_check_utc")
    if last and (now_utc - dt.datetime.fromisoformat(last)).total_seconds() < every * 60:
        return
    meta["last_check_utc"] = now_utc.isoformat()

    token = _github_token()
    if not token:
        _write_meta(state_dir, meta)
        logger.log("Cloud scan: no GitHub credential available from git -- skipped.")
        return
    repo = os.environ.get("WATCHLIST_MONITOR_CLOUD_REPO", DEFAULT_REPO)
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
    resp = requests.get(f"https://api.github.com/repos/{repo}/actions/artifacts",
                        params={"name": ARTIFACT_NAME, "per_page": 5}, headers=headers,
                        timeout=30, verify=_verify())
    resp.raise_for_status()
    artifacts = [a for a in resp.json().get("artifacts", []) if not a.get("expired")]
    if not artifacts:
        _write_meta(state_dir, meta)
        logger.log("Cloud scan: no monitor-scan artifact in the cloud yet.")
        return
    newest = max(artifacts, key=lambda a: a.get("created_at", ""))
    if newest["id"] == meta.get("artifact_id") and (Path(state_dir) / FILE_NAME).exists():
        _write_meta(state_dir, meta)
        return

    # requests drops the Authorization header on the cross-host redirect to blob storage.
    blob = requests.get(newest["archive_download_url"], headers=headers, timeout=120, verify=_verify())
    blob.raise_for_status()
    with zipfile.ZipFile(io.BytesIO(blob.content)) as z:
        names = [n for n in z.namelist() if n.endswith(".json.gz")]
        if not names:
            raise ValueError("artifact has no .json.gz file")
        data = z.read(names[0])
    json.loads(gzip.decompress(data))  # validate before replacing the copy we have
    target = Path(state_dir) / FILE_NAME
    tmp = target.with_suffix(".tmp")
    tmp.write_bytes(data)
    tmp.replace(target)
    meta.update(artifact_id=newest["id"], artifact_created_at=newest.get("created_at"))
    _write_meta(state_dir, meta)
    logger.log(f"Cloud scan: downloaded artifact {newest['id']} (created {newest.get('created_at')}).")


def load(state_dir: str) -> dict | None:
    """Return the downloaded cloud scan in scan_cache's shape, or None."""
    path = Path(state_dir) / FILE_NAME
    if not path.exists():
        return None
    try:
        payload = json.loads(gzip.decompress(path.read_bytes()))
        import pandas as pd

        results = []
        for r in payload.get("results") or []:
            dates = r.pop("daily_dates", None)
            if dates:
                r["daily_df"] = pd.DataFrame(index=pd.to_datetime(dates))
            results.append(r)
        scan_time = dt.datetime.fromisoformat(payload["scan_time"]) if payload.get("scan_time") else None
        return {"results": results, "scan_time": scan_time, "source": "cloud"}
    except Exception:  # noqa: BLE001 - a bad download must never stop the Monitor
        return None


def pick_newer(local: dict | None, local_saved_utc: dt.datetime | None, cloud: dict | None) -> dict | None:
    """The cloud scan wins when it is newer than the local one (or there is no local one)."""
    if cloud is None or not isinstance(cloud.get("scan_time"), dt.datetime):
        return local
    if local is None or local_saved_utc is None:
        return cloud
    return cloud if cloud["scan_time"].astimezone(dt.timezone.utc) > local_saved_utc else local
