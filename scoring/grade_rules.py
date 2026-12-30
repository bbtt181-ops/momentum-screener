"""
Final status/grade consistency rules (added 30.12.2026), applied to every
scan result after scoring, so the Scanner table, A+ Setups, Watchlist, CSV
export and the daily email all see the same thing:

1. RS hard filter (optional, cfg.rs_hard_filter, default off): RS 6-month <= 0
   -> grade REJECT.
2. A+ requires an actual breakout today (status BREAKOUT); otherwise the
   grade is capped at A. (Later statuses PASSED / EXTENDED are already capped
   at B by the scoring.)
3. A REJECT grade cannot be READY or WATCH: the status becomes REJECTED, so
   rejected stocks never reach the Watchlist.
"""

from __future__ import annotations


def apply_rules(result: dict, cfg) -> dict:
    if not result.get("ok"):
        return result
    notes = []
    rs = result.get("rs") or {}

    if getattr(cfg, "rs_hard_filter", False):
        rs6 = rs.get("rs_6m")
        if rs6 is not None and rs6 <= 0 and result["grade"] != "REJECT":
            result["grade"] = "REJECT"
            notes.append(f"RS 6M {rs6:+.1f}% vs {getattr(cfg, 'rs_benchmark_symbol', 'SPY')} -- hard filter requires > 0")

    if result["grade"] == "A+" and result["status"] != "BREAKOUT":
        result["grade"] = "A"
        notes.append(f"A+ needs a breakout today -- capped at A (status {result['status']})")

    if result["grade"] == "REJECT" and result["status"] in ("READY", "WATCH"):
        notes.append(f"Grade REJECT -- status {result['status']} changed to REJECTED")
        result["status"] = "REJECTED"

    result["rule_notes"] = notes
    return result
