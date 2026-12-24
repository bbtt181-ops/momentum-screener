"""
Stage 2 base engine (added 19.12.2026). Enabled with cfg.base_engine = "v2".

Everything here uses only bars up to the scan date (no look-ahead).

1. Anchor: start of the current First Leg run, with gaps of up to
   cfg.leg_anchor_gap_days below the threshold merged into the run, so a quiet
   base doesn't reset the anchor.
2. Leg top: walking forward from the anchor, the running high becomes the leg
   top once price pulls back at least cfg.leg_top_pullback_atr x ATR from it.
3. Base: starts at the leg top. Resistance = the leg-top high, fixed for the
   whole base. Entry = resistance x (1 + entry_buffer_pct).
4. The base closes on the first close at/above entry after a close below it
   (breakout day). After that, a new base needs a new leg top.
5. Invalid base: deeper than cfg.max_base_depth_pct, a close below the level the
   leg launched from, or cfg.ema50_break_days closes in a row below EMA50 by >2%.
6. Higher low: the latest confirmed swing low after the base's lowest point that
   is above it. Stop goes under it (or under the base low if there is none).
"""

from __future__ import annotations

from dataclasses import dataclass, field

import numpy as np
import pandas as pd


@dataclass
class BaseV2:
    found: bool = False                    # a valid base of at least min_consolidation_days exists
    leg_extending: bool = False            # leg top not confirmed yet
    invalidated: bool = False
    invalidation_reason: str = ""
    anchor_date: pd.Timestamp | None = None
    leg_top_date: pd.Timestamp | None = None
    resistance: float | None = None
    start_date: pd.Timestamp | None = None
    end_date: pd.Timestamp | None = None   # last bar of the base (day before breakout, or today)
    days: int = 0
    base_low: float | None = None
    base_low_date: pd.Timestamp | None = None
    depth_pct: float | None = None
    tight_range_pct: float | None = None
    final_low: float | None = None          # low of the last tight_window_days of the base (final contraction)
    higher_low: bool = False
    higher_low_price: float | None = None
    higher_low_date: pd.Timestamp | None = None
    leg_gain_pct: float | None = None
    breakout_date: pd.Timestamp | None = None   # set when the base already broke out (today or earlier)
    ema20_violation_days: int = 0
    notes: list = field(default_factory=list)

    # compatibility with ConsolidationResult consumers
    @property
    def consolidation_low(self):
        return self.base_low

    @property
    def touched_ema(self):
        return True


def anchor_with_gaps(confirmed: pd.Series, max_gap: int) -> pd.Timestamp | None:
    if not confirmed.any():
        return None
    vals = confirmed.values
    pos = int(np.flatnonzero(vals)[-1])
    start = pos
    gap = 0
    i = pos - 1
    while i >= 0:
        if vals[i]:
            start = i
            gap = 0
        else:
            gap += 1
            if gap > max_gap:
                break
        i -= 1
    return confirmed.index[start]


def _swing_lows(low: np.ndarray, n: int, last_usable: int) -> list[int]:
    """Indices i with low[i] <= the n bars on each side, confirmed only when i+n <= last_usable."""
    out = []
    for i in range(n, last_usable - n + 1):
        w = low[i - n:i + n + 1]
        if low[i] <= w.min():
            out.append(i)
    return out


def find_base_v2(df: pd.DataFrame, first_leg_confirmed: pd.Series, cfg) -> BaseV2:
    res = BaseV2()
    anchor = anchor_with_gaps(first_leg_confirmed, cfg.leg_anchor_gap_days)
    if anchor is None:
        res.notes.append("no First Leg")
        return res
    res.anchor_date = anchor

    hi = df["High"].values
    lo = df["Low"].values
    cl = df["Close"].values
    atr = df["ATR"].values
    ema20 = df["EMA_mid"].values
    ema50 = df["EMA_slow"].values
    n = len(df)
    a = df.index.get_loc(anchor)
    launch_low = float(np.nanmin(lo[max(0, a - 20):a + 1]))
    buf = cfg.entry_buffer_pct
    k = cfg.leg_top_pullback_atr

    seg_start = a                 # where the current leg's run-up starts
    seg_low = launch_low
    i = a
    top_i = None
    while True:
        # ---- find the next leg top from i ----
        run_hi_i = i
        top_i = None
        j = i
        while j < n:
            if hi[j] >= hi[run_hi_i]:
                run_hi_i = j
            a_t = atr[run_hi_i] if not np.isnan(atr[run_hi_i]) else 0.0
            if j > run_hi_i and a_t > 0 and lo[j] <= hi[run_hi_i] - k * a_t:
                top_i = run_hi_i
                break
            j += 1
        if top_i is None:
            res.leg_extending = True
            res.notes.append("leg still extending - no pullback from the high yet")
            return res

        R = float(hi[top_i])
        entry = R * (1 + buf)
        leg_low = float(np.nanmin(lo[seg_start:top_i + 1])) if seg_start == a else seg_low
        leg_low = min(leg_low, launch_low) if seg_start == a else leg_low
        # ---- walk the base ----
        breakout_i = None
        invalid = ""
        below50 = 0
        viol = 0
        base_low_i = top_i
        for m in range(top_i + 1, n):
            if lo[m] < lo[base_low_i]:
                base_low_i = m
            depth = (R - lo[base_low_i]) / R
            if depth > cfg.max_base_depth_pct:
                invalid = f"base deeper than {cfg.max_base_depth_pct:.0%}"
            if cl[m] < launch_low:
                invalid = "close below the level the First Leg launched from"
            if not np.isnan(ema50[m]) and cl[m] < ema50[m] * 0.98:
                below50 += 1
                if below50 >= cfg.ema50_break_days:
                    invalid = f"{cfg.ema50_break_days} closes in a row below EMA50"
            else:
                below50 = 0
            if not np.isnan(ema20[m]) and cl[m] < ema20[m] * (1 - cfg.ema20_close_violation_pct):
                viol += 1
            if invalid:
                break
            if cl[m] >= entry and cl[m - 1] < entry:
                breakout_i = m
                break

        last_i = (breakout_i - 1) if breakout_i is not None else (m if invalid else n - 1)
        if top_i + 1 > n - 1:
            last_i = top_i

        res.leg_top_date = df.index[top_i]
        res.resistance = R
        res.start_date = df.index[top_i]
        res.end_date = df.index[max(top_i, last_i)]
        res.leg_gain_pct = R / leg_low - 1 if leg_low and leg_low > 0 else None
        window = slice(top_i, max(top_i, last_i) + 1)
        wl = lo[window]
        bl_rel = int(np.argmin(wl))
        res.base_low = float(wl[bl_rel])
        res.base_low_date = df.index[top_i + bl_rel]
        res.days = max(top_i, last_i) - top_i + 1
        res.depth_pct = (R - res.base_low) / R
        res.ema20_violation_days = viol
        tail = slice(max(top_i, last_i - cfg.tight_window_days + 1), max(top_i, last_i) + 1)
        res.tight_range_pct = (float(np.max(hi[tail])) - float(np.min(lo[tail]))) / R
        res.final_low = float(np.min(lo[tail]))

        # higher low: latest confirmed swing low after the base low, above it
        bl_abs = top_i + bl_rel
        sw = [s for s in _swing_lows(lo, cfg.higher_low_fractal, max(top_i, last_i)) if s > bl_abs]
        sw = [s for s in sw if lo[s] > res.base_low * (1 + cfg.higher_low_min_gap_pct)]
        if sw:
            s = sw[-1]
            res.higher_low = True
            res.higher_low_price = float(lo[s])
            res.higher_low_date = df.index[s]
        else:
            res.higher_low = False
            res.higher_low_price = None
            res.higher_low_date = None

        if invalid:
            res.invalidated = True
            res.invalidation_reason = invalid
            res.found = False
            return res

        if breakout_i is None:
            res.breakout_date = None
            res.found = res.days >= cfg.min_consolidation_days
            if not res.found:
                res.notes.append(f"base only {res.days} days old")
            return res

        # broke out on breakout_i
        res.breakout_date = df.index[breakout_i]
        res.found = res.days >= cfg.min_consolidation_days
        if breakout_i == n - 1:
            return res
        # look for a NEW leg top after the breakout; if none yet, this base stays the latest
        nxt_low = float(np.nanmin(lo[top_i:breakout_i + 1]))
        save = BaseV2(**{f: getattr(res, f) for f in res.__dataclass_fields__})
        seg_start, seg_low, i = breakout_i, nxt_low, breakout_i
        # probe for another confirmed top; if not found, return the broken-out base
        run_hi_i = i
        probe_top = None
        for j in range(i, n):
            if hi[j] >= hi[run_hi_i]:
                run_hi_i = j
            a_t = atr[run_hi_i] if not np.isnan(atr[run_hi_i]) else 0.0
            if j > run_hi_i and a_t > 0 and lo[j] <= hi[run_hi_i] - k * a_t:
                probe_top = run_hi_i
                break
        if probe_top is None:
            return save
        res = BaseV2(anchor_date=anchor)
        # continue the outer loop from the breakout to evaluate the next base
