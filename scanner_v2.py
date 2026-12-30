"""
Stage 2 scoring path (cfg.base_engine = "v2"), added 19.12.2026.
Uses patterns/base_v2.py for the base and produces a result dict with the same
keys as scanner.scan_ticker_from_df, so the email, app and monitor keep working.
"""

from __future__ import annotations

import numpy as np
import pandas as pd

from patterns.base_v2 import find_base_v2
from patterns.vcp import compute_vcp_score
from patterns.breakout import evaluate_breakout
from scoring.entry_stop import compute_ideal_entry, stop_quality_score
from scoring.setup_score import compute_entry_quality, compute_setup_score
from scoring.explain import build_explanation
from scoring import benchmark as benchmark_mod


def _clip(x, lo=0.0, hi=100.0):
    return float(np.clip(x, lo, hi))


def _base_quality(base, cfg) -> float:
    if not base.start_date:
        return 0.0
    days = _clip((base.days / max(1, cfg.min_consolidation_days)) * 60)
    depth = _clip((cfg.max_base_depth_pct - (base.depth_pct or 0)) / (cfg.max_base_depth_pct - 0.15) * 100) if (base.depth_pct or 0) > 0.15 else 100.0
    tight = _clip((0.15 - (base.tight_range_pct or 1)) / (0.15 - 0.06) * 100) if (base.tight_range_pct or 1) > 0.06 else 100.0
    viol = _clip(100 - base.ema20_violation_days * 20)
    return round(0.25 * days + 0.30 * depth + 0.30 * tight + 0.15 * viol, 1)


def build_result(ticker, daily, weekly, cfg, as_of, result) -> dict:
    cur = daily.iloc[-1]
    prev = daily.iloc[-2]
    today = daily.index[-1]
    close = float(cur["Close"])
    atr = float(cur["ATR"]) if pd.notna(cur["ATR"]) else None

    rs = benchmark_mod.relative_strength(daily)
    base = find_base_v2(daily, daily["FirstLegConfirmed"], cfg)
    first_leg_ok = base.anchor_date is not None

    R = base.resistance
    entry_plan = compute_ideal_entry(R, close, atr, cfg)
    entry = entry_plan.ideal_entry

    # breakout candle checks (close-above is handled by the base engine's cross rule)
    brk = evaluate_breakout(cur, prev, R, cfg) if R else {"is_breakout": False, "quality": 0.0, "checks": {}}
    candle_ok = bool(brk.get("checks")) and all(v for k, v in brk["checks"].items() if k != "close_above_resistance")
    broke_today = base.breakout_date is not None and base.breakout_date == today

    # volume: today vs the 50 days before today
    vol = daily["Volume"]
    avg50 = float(vol.iloc[-51:-1].mean()) if len(vol) > 51 else float(vol.iloc[:-1].mean())
    rel50 = float(cur["Volume"]) / avg50 if avg50 > 0 else 1.0
    contraction = 50.0
    if base.start_date is not None:
        w = daily.loc[base.start_date:base.end_date]
        if len(w) >= 6:
            third = max(1, len(w) // 3)
            r = w["Volume"].iloc[-third:].mean() / max(1.0, w["Volume"].iloc[:third].mean())
            contraction = _clip((1.3 - r) / (1.3 - 0.6) * 100)
    bo_vol = _clip((rel50 - 1.0) / 1.0 * 100)
    volume_score = round(0.4 * contraction + 0.6 * bo_vol, 1)

    # stop: under the higher low, else under the base low
    stop = stop_pct = risk = None
    too_wide = False
    method = ""
    if base.start_date is not None and atr:
        # tightest structural support: the final contraction's low, or a higher low above it
        level = base.final_low if base.final_low is not None else base.base_low
        method = "Final contraction low - ATR buffer"
        if base.higher_low and base.higher_low_price is not None and base.higher_low_price > level:
            level = base.higher_low_price
            method = "Higher Low - ATR buffer"
        stop = level - cfg.atr_stop_multiplier * atr
        ref = max(entry or close, close)
        stop_pct = (ref - stop) / ref * 100
        risk = ref - stop
        too_wide = stop_pct > cfg.max_stop_percent

    # status
    if not first_leg_ok or base.invalidated or base.leg_extending:
        status = "REJECTED"
    elif not base.found:
        status = "WATCH" if base.start_date is not None else "REJECTED"
    elif broke_today:
        status = "BREAKOUT" if (candle_ok and not entry_plan.extended) else "PASSED"
    elif base.breakout_date is not None:
        status = "EXTENDED" if entry_plan.extended else "PASSED"
    elif entry_plan.distance_to_entry_pct is not None and entry_plan.distance_to_entry_pct >= -cfg.ready_proximity_pct:
        status = "READY"
    else:
        status = "WATCH"

    touches = 1
    if R and base.start_date is not None:
        w = daily.loc[base.start_date:base.end_date]
        piv = w.loc[w["FractalHigh"], "High"]
        touches = max(1, int((piv >= R * (1 - cfg.resistance_cluster_tolerance_pct * 1.5)).sum()))
    resistance_quality = _clip(60 + 20 * (touches - 1))

    vcp = compute_vcp_score(daily, base, cfg) if base.start_date is not None else {"VCPScore": 0.0, "components": {}}
    entry_quality = compute_entry_quality(
        distance_to_entry_pct=entry_plan.distance_to_entry_pct, close=close,
        ema20=float(cur["EMA_mid"]) if pd.notna(cur["EMA_mid"]) else None,
        breakout_quality=brk["quality"], atr=atr, current_price=close,
        ideal_entry=entry, stop_pct=stop_pct, cfg=cfg)
    ema_ok = bool(cur.get("EMAStructureOK", False))

    components = {
        "first_leg": float(cur["FirstLegScore"]),
        "weekly_alignment": float(cur["WeeklyAlignmentScore"]),
        "ema_structure": 100.0 if ema_ok else 30.0,
        "ema_expansion": float(cur["EMAExpansionScore"]),
        "cml": float(cur["CMLScore"]),
        "consolidation_quality": _base_quality(base, cfg),
        "vcp": vcp["VCPScore"],
        "higher_low": 100.0 if base.higher_low else 0.0,
        "resistance_quality": resistance_quality,
        "breakout_quality": brk["quality"],
        "volume": volume_score,
        "entry_quality": entry_quality,
        "stop_quality": stop_quality_score(stop_pct, cfg),
        "relative_strength": rs["score"],
    }
    setup = compute_setup_score(components, cfg, status=status)
    grade = setup["Grade"]
    if too_wide or status == "REJECTED":
        grade = "REJECT"
    elif grade in ("A+", "A"):
        if status in ("PASSED", "EXTENDED"):
            grade = "B"            # the entry moment has gone by
        elif status == "BREAKOUT" and rel50 < cfg.breakout_min_rel_volume:
            grade = "B"            # breakout without volume

    result.update({
        "ok": True, "as_of": (as_of or today.date()), "price": close, "status": status,
        "setup_score": setup["SetupScore"], "grade": grade,
        "momentum_gate_avg": setup.get("MomentumGateAvg"), "grading_version": cfg.grading_version,
        "base_engine": "v2", "components": components,
        "resistance": R, "resistance_strength": touches, "resistance_method": "leg-top high (fixed for the base)",
        "ideal_entry": entry, "distance_to_entry_pct": entry_plan.distance_to_entry_pct,
        "extended": entry_plan.extended, "stop": stop, "stop_pct": stop_pct, "stop_method": method,
        "risk_per_share": risk, "stop_too_wide": too_wide, "ema_structure_ok": ema_ok,
        "ema_expansion_score": float(cur["EMAExpansionScore"]), "cml_score": float(cur["CMLScore"]),
        "cml_green": bool(cur["CMLGreen"]), "atr": atr,
        "adr": float(cur["ADR"]) if pd.notna(cur["ADR"]) else None,
        "ema8": float(cur["EMA_fast"]), "ema20": float(cur["EMA_mid"]), "ema50": float(cur["EMA_slow"]),
        "weekly_ema8": float(weekly["Close"].ewm(span=cfg.weekly_ema_fast, adjust=False).mean().iloc[-1]) if len(weekly) else None,
        "weekly_ema10": float(weekly["Close"].ewm(span=cfg.weekly_ema_slow, adjust=False).mean().iloc[-1]) if len(weekly) else None,
        "first_leg": {"confirmed": first_leg_ok, "date": base.anchor_date,
                      "score": float(cur["FirstLegScore"]), "weekly_score": float(cur["WeeklyAlignmentScore"])},
        "consolidation": {
            "found": base.found, "start_date": base.start_date, "end_date": base.end_date, "days": base.days,
            "min_days": cfg.min_consolidation_days, "higher_low": base.higher_low,
            "higher_low_price": base.higher_low_price, "higher_low_date": base.higher_low_date,
            "consolidation_low": base.base_low, "ema20_violation_days": base.ema20_violation_days,
            "invalidated": base.invalidated, "invalidation_reason": base.invalidation_reason,
            "note": "; ".join(base.notes) if base.notes else None,
            "depth_pct": base.depth_pct, "tight_range_pct": base.tight_range_pct,
            "leg_gain_pct": base.leg_gain_pct, "breakout_date": base.breakout_date,
        },
        "vcp": vcp,
        "resistance_detail": {"resistance": R, "strength": touches, "method": "leg-top high"},
        "breakout": {**brk, "is_breakout": status == "BREAKOUT"},
        "volume": {"VolumeScore": volume_score, "RelativeVolume": round(rel50, 2),
                   "VolumeContractionScore": round(contraction, 1), "BreakoutVolumeScore": round(bo_vol, 1)},
        "rs": rs,
        "daily_df": daily, "weekly_df": weekly,
    })
    result["explanation"] = build_explanation(result)
    return result
