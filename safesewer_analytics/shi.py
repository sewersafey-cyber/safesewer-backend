"""SHI - Sewer Health Index (0-100, higher = better operational condition).

    SHI = 100 - (0.35 W + 0.30 D + 0.20 O + 0.15 Q)      (SafeSewer.pdf, section 4)

Each part is 0-100 where 100 = worst:
  W  water-level abnormality : normal level creeping up vs the 14-day profile,
                               or water staying high for longer than usual today
  D  drainage recovery       : median DRP of the last 3 drain events (7 days)
  O  overflow risk           : how close the water is to overflow, and how
                               soon it would get there at the current rise rate
  Q  data-quality penalty    : missing readings, stale data, stuck sensor

SHI describes the condition of the PIPE NETWORK for maintenance planning.
It says nothing about whether a person may enter a manhole, and it never
uses gas readings. Worker safety alarms are a separate system.

We deliberately do not attach labels such as "Good" or "Critical": those need
field data and municipal engineers first (PDF section 4). If data quality is
poor, SHI is returned as null with status "insufficient_data".
"""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

from . import config as C
from .drp import Event
from .series import Point, valid, window, percentile, median, clamp, minutes, level_at_end, typical_interval_s


def _water_abnormality(points: list[Point], now: datetime, base: float, overflow: float) -> tuple[float, list[dict], dict]:
    reasons, info = [], {}
    recent = window(points, now - timedelta(hours=C.RECENT_BASELINE_HOURS), now)
    rvals = [v for _, v in valid(recent)]
    headroom = max(overflow - base, 1.0)

    recent_base = percentile(rvals, C.BASELINE_PERCENTILE)
    drift = (recent_base - base) if recent_base is not None else 0.0
    drift_score = 100.0 * clamp(2.0 * drift / headroom)   # drift of half the headroom = 100
    info["normal_level_cm"] = round(base, 1)
    info["normal_level_last_24h_cm"] = None if recent_base is None else round(recent_base, 1)
    if drift_score >= 10:
        reasons.append({"key": "shi.reason.normal_level_up",
                        "text": f"Normal water level is {drift:.0f} cm higher than usual today",
                        "values": {"cm": round(drift, 1)}})

    # Time spent high today vs. the usual share of time spent high
    high = base + C.EVENT_RISE_CM
    allv = [v for _, v in valid(points)]
    usual_frac = sum(v > high for v in allv) / len(allv) if allv else 0.0
    today_frac = sum(v > high for v in rvals) / len(rvals) if rvals else 0.0
    excess = max(0.0, today_frac - usual_frac)
    high_score = 100.0 * clamp(excess / 0.25)              # 6 extra hours high in a day = 100
    info["hours_high_last_24h"] = round(today_frac * 24, 1)
    info["usual_hours_high_per_day"] = round(usual_frac * 24, 1)
    if high_score >= 10:
        reasons.append({"key": "shi.reason.stayed_high",
                        "text": f"Water stayed high for {today_frac*24:.1f} h today (usual {usual_frac*24:.1f} h)",
                        "values": {"hours": round(today_frac * 24, 1), "usual_hours": round(usual_frac * 24, 1)}})
    return max(drift_score, high_score), reasons, info


def _drainage(events: list[Event], now: datetime) -> tuple[Optional[float], list[dict], dict]:
    recent = [e for e in events if e.peak_at >= now - timedelta(days=7)]
    if not recent:
        return 0.0, [], {"events_last_7d": 0}
    scored = [e for e in recent if e.drp is not None][-C.DRP_EVENTS_FOR_SHI:]
    info = {"events_last_7d": len(recent), "events_used": len(scored)}
    if not scored:
        return None, [{"key": "shi.reason.drp_learning", "text": "Still learning this manhole's usual drain time"}], info
    d = median([e.drp for e in scored])
    reasons = []
    last = scored[-1]
    if d >= 10 or last.drp >= 10:
        if last.status == "not_recovered":
            el = last.elapsed_min
            took = f"{el/60:.1f} h" if el >= 120 else f"{el:.0f} min"
            text = (f"Water has not drained back to normal after {took} "
                    f"(usually about {last.usual_recovery_min:.0f} min)")
            key = "shi.reason.not_drained"
        else:
            text = (f"Last time, water took {last.ratio:.1f}x longer than usual to drain "
                    f"({last.recovery_min:.0f} min vs usual {last.usual_recovery_min:.0f} min)")
            key = "shi.reason.slow_recovery"
        reasons.append({"key": key, "text": text,
                        "values": {"ratio": round(last.ratio, 2), "minutes": round(last.elapsed_min),
                                   "usual_minutes": round(last.usual_recovery_min)}})
    return d, reasons, info


def _overflow(points: list[Point], now: datetime, base: float, overflow: float, interval_s: float) -> tuple[float, list[dict], dict]:
    step_min = interval_s / 60.0
    level = level_at_end(points, now, span_min=max(5.0, 1.5 * step_min))
    if level is None:
        return 0.0, [], {"level_now_cm": None}
    frac = clamp((level - base) / max(overflow - base, 1.0))
    o_level = 100.0 * frac ** 2          # gentle near normal, steep near overflow

    # rise rate over the last 15 min (median of first 3 vs last 3 points)
    # at least 15 min, or 3 readings when they come slowly (10 min apart -> 30 min)
    span = max(C.RISE_RATE_WINDOW_MIN, 3 * step_min + 1)
    w = valid(window(points, now - timedelta(minutes=span), now))
    rate = 0.0
    if len(w) >= 6 and minutes(w[0][0], w[-1][0]) >= 5:
        a = median([v for _, v in w[:3]]); b = median([v for _, v in w[-3:]])
        rate = (b - a) / minutes(w[1][0], w[-2][0])
    elif len(w) >= 2 and minutes(w[0][0], w[-1][0]) >= 5:     # few slow readings: first vs last
        rate = (w[-1][1] - w[0][1]) / minutes(w[0][0], w[-1][0])
    o_rate, tto = 0.0, None
    if level >= overflow:
        o_rate, tto = 100.0, 0.0
    elif rate > 0.1:
        tto = (overflow - level) / rate
        o_rate = 100.0 * clamp(1.0 - tto / C.OVERFLOW_HORIZON_MIN)
    o = max(o_level, o_rate)
    info = {"level_now_cm": round(level, 1), "overflow_level_cm": overflow,
            "rise_cm_per_min": round(rate, 2), "minutes_to_overflow_at_this_rate": None if tto is None else round(tto)}
    reasons = []
    if o >= 10:
        txt = f"Water is at {level:.0f} cm, overflow at {overflow:.0f} cm"
        if tto is not None and o_rate >= o_level:
            txt += f"; at this rise it would reach overflow in about {tto:.0f} min"
        reasons.append({"key": "shi.reason.overflow_risk", "text": txt,
                        "values": {"level_cm": round(level, 1), "overflow_cm": overflow,
                                   "minutes": None if tto is None else round(tto)}})
    return o, reasons, info


def _data_quality(points: list[Point], now: datetime, interval_s: float) -> tuple[float, list[dict], dict, bool]:
    start = now - timedelta(hours=C.SHI_WINDOW_HOURS)
    w = window(points, start, now)
    vals = valid(w)
    expected = C.SHI_WINDOW_HOURS * 3600 / interval_s
    late_min = max(5.0, 2 * interval_s / 60.0)     # one missed reading is not "stale"
    completeness = min(1.0, len(vals) / expected)
    stale_min = minutes(vals[-1][0], now) if vals else float("inf")

    # stuck sensor: longest run of identical readings (0.1 cm)
    longest, run_start, prev = 0.0, None, None
    for t, v in vals:
        r = round(v, 1)
        if r != prev:
            run_start, prev = t, r
        longest = max(longest, minutes(run_start, t))
    flat = longest >= C.FLATLINE_MIN

    q = 100.0 * (1.0 - completeness)
    q += 30.0 if flat else 0.0
    q += 50.0 * clamp(stale_min / C.MAX_STALE_MIN) if stale_min > late_min else 0.0
    q = min(100.0, q)

    reasons = []
    if completeness < 0.95:
        reasons.append({"key": "shi.reason.missing_data",
                        "text": f"Only {completeness*100:.0f} % of expected readings arrived in the last 24 h",
                        "values": {"pct": round(completeness * 100)}})
    if flat:
        reasons.append({"key": "shi.reason.sensor_stuck",
                        "text": f"Water sensor gave the same value for {longest/60:.1f} h (may be stuck)",
                        "values": {"hours": round(longest / 60, 1)}})
    if stale_min > late_min:
        reasons.append({"key": "shi.reason.stale",
                        "text": "No reading received in the last " + ("24 h" if stale_min == float("inf") else f"{stale_min:.0f} min"),
                        "values": {"minutes": None if stale_min == float("inf") else round(stale_min)}})
    insufficient = completeness < C.MIN_COMPLETENESS or stale_min > max(C.MAX_STALE_MIN, 3 * interval_s / 60.0)
    info = {"completeness_pct": round(completeness * 100, 1),
            "reading_interval_s": round(interval_s),
            "last_reading_min_ago": None if stale_min == float("inf") else round(stale_min, 1),
            "longest_flat_min": round(longest)}
    return q, reasons, info, insufficient


def shi_from_components(comps: dict, weights: dict = C.SHI_WEIGHTS) -> float:
    """SHI = 100 - sum(weight * component). Components are 0-100, 100 = worst."""
    return 100.0 - sum(weights[k] * comps[k] for k in weights)


def compute_shi(points: list[Point], events: list[Event], base: Optional[float],
                now: datetime, overflow_cm: float) -> dict:
    interval_s = typical_interval_s(points, C.EXPECTED_INTERVAL_S)
    q, q_reasons, q_info, insufficient = _data_quality(points, now, interval_s)
    if base is None or insufficient:
        return {"status": "insufficient_data", "score": None, "components": {"data_quality_penalty": round(q, 1)},
                "weights": C.SHI_WEIGHTS, "reasons": q_reasons, "details": {"data_quality": q_info}}

    w, w_reasons, w_info = _water_abnormality(points, now, base, overflow_cm)
    d, d_reasons, d_info = _drainage(events, now)
    o, o_reasons, o_info = _overflow(points, now, base, overflow_cm, interval_s)

    comps = {"water_abnormality": w, "drainage_recovery": d, "overflow_risk": o, "data_quality_penalty": q}
    weights = dict(C.SHI_WEIGHTS)
    status = "ok"
    if d is None:                         # still learning drain times: score from the other three
        status = "partial"
        weights.pop("drainage_recovery")
        total = sum(weights.values())
        weights = {k: v / total for k, v in weights.items()}
    score = shi_from_components(comps, weights)

    # reasons, biggest contributor first
    contrib = {k: weights.get(k, 0) * (comps[k] or 0) for k in comps}
    order = sorted(contrib, key=contrib.get, reverse=True)
    by_comp = {"water_abnormality": w_reasons, "drainage_recovery": d_reasons,
               "overflow_risk": o_reasons, "data_quality_penalty": q_reasons}
    reasons = [r for k in order for r in by_comp[k]]

    return {
        "status": status,
        "score": round(score, 1),
        "components": {k: (None if v is None else round(v, 1)) for k, v in comps.items()},
        "weights": {k: round(v, 3) for k, v in weights.items()},
        "reasons": reasons,
        "details": {"water": w_info, "drainage": d_info, "overflow": o_info, "data_quality": q_info},
    }
