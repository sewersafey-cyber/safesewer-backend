"""SIMULATED data for two manholes. Every reading carries "simulated": true.

This is made-up data shaped to look like a sewer, so DRP/SHI can be built and
demonstrated before real nodes are installed. It proves the software logic
works on these patterns. It does NOT prove anything about a real sewer.

Model (per manhole):
  level = normal dry-weather level
        + small morning/evening bumps (people using water, IST 08:00 and 20:00)
        + rain events (quick rise, then exponential drain-down)
        + sensor noise (+/-0.6 cm) and rare missing readings
  Downstream (MH-PN-002) sees each storm ~10 min after upstream (MH-PN-001).

Scenarios:
  normal       both manholes drain as usual
  blockage     MH-PN-002 drains 1.8x -> 3x slower over the last 3 days and its
               normal level creeps up ~5 cm (typical partial-blockage sign)
  rain_surge   a big storm in the last hour: water very high at both, but
               draining speed is normal
  sensor_fault MH-PN-001 loses most readings today, gets stuck for 3 h, then
               goes silent for 45 min
"""
from __future__ import annotations

import math
import random
from datetime import datetime, timedelta, timezone

from . import config as C

SCENARIOS = ("normal", "blockage", "rain_surge", "sensor_fault")
IST = timedelta(hours=5, minutes=30)

NODES = {
    "MH-PN-001": {"device_id": "SS-PN-001", "base_cm": 25.0, "tau_min": 29.0, "delay_min": 0, "peak_x": 1.0},
    "MH-PN-002": {"device_id": "SS-PN-002", "base_cm": 30.0, "tau_min": 35.0, "delay_min": 10, "peak_x": 1.1},
}


def _storms(rng: random.Random, start: datetime, end: datetime, scenario: str) -> list[dict]:
    """Storm list for the upstream manhole. Times are when the rise starts."""
    storms, t = [], start + timedelta(hours=rng.uniform(6, 20))
    recent_cut = end - timedelta(days=3)
    while t < recent_cut:
        storms.append({"t": t, "peak": rng.uniform(25, 60), "rise_min": rng.uniform(15, 30)})
        t += timedelta(hours=rng.uniform(26, 60))
    # fixed recent storms so every scenario has events to look at
    for h, pk in ((62, 40), (33, 45), (6, 42)):
        storms.append({"t": end - timedelta(hours=h), "peak": pk, "rise_min": 20})
    if scenario == "rain_surge":
        storms.append({"t": end - timedelta(minutes=50), "peak": 85, "rise_min": 40})
    return storms


def _level(t: datetime, node: dict, storms: list[dict], end: datetime, mh: str, scenario: str) -> float:
    local_h = ((t + IST).hour + (t + IST).minute / 60.0)
    diurnal = 4.0 * math.exp(-((local_h - 8) ** 2) / 4.5) + 3.0 * math.exp(-((local_h - 20) ** 2) / 4.5)
    base = node["base_cm"]
    tau_x = 1.0
    blocked = scenario == "blockage" and mh == "MH-PN-002"
    days_left = (end - t).total_seconds() / 86400.0
    if blocked and days_left < 3:
        progress = 1.0 - days_left / 3.0                 # 0 -> 1 over the last 3 days
        base += 5.0 * progress
    level = base + diurnal
    for s in storms:
        t0 = s["t"] + timedelta(minutes=node["delay_min"])
        dt = (t - t0).total_seconds() / 60.0
        if dt < 0 or dt > 24 * 60:
            continue
        peak = s["peak"] * node["peak_x"]
        if blocked and (end - t0).total_seconds() < 3 * 86400:
            p = 1.0 - (end - t0).total_seconds() / (3 * 86400)
            tau_x = 1.8 + 1.2 * p                        # 1.8x -> 3x slower
        else:
            tau_x = 1.0
        if dt <= s["rise_min"]:
            level += peak * math.sin(0.5 * math.pi * dt / s["rise_min"])
        else:
            level += peak * math.exp(-(dt - s["rise_min"]) / (node["tau_min"] * tau_x))
    return level


CM_PER_MM = 5.0        # water rise per mm/h of rain (made-up runoff factor, tune later)
MIN_RAIN_MM = 1.0      # ignore drizzle below 1 mm/h


def load_rain(path: str) -> list[tuple[datetime, float]]:
    """Hourly rain file written from Open-Meteo (see data/README.md)."""
    import json
    from .series import parse_ts
    with open(path) as f:
        d = json.load(f)
    return [(parse_ts(h["ts"]), h["precip_mm"] or 0.0) for h in d["hourly"]]


def _rain_storms(rain: list, start: datetime, end: datetime, days: int) -> tuple[list[dict], datetime]:
    """Replay a REAL 14-day rain pattern so it ends 'now'. Picks the stretch with the
    most separate showers in its last 3 days and a dry last 8 hours."""
    hours = days * 24
    best, best_i = -1, 0
    for i in range(0, len(rain) - hours):
        last3 = [p >= MIN_RAIN_MM for _, p in rain[i + hours - 72:i + hours]]
        if any(last3[-8:]):
            continue                       # want the last few hours dry, so drains can be judged
        episodes = sum(1 for k in range(1, len(last3)) if last3[k] and not last3[k - 1])
        if episodes > best:
            best, best_i = episodes, i
    chunk = rain[best_i:best_i + hours]
    shift = end - (chunk[-1][0] + timedelta(hours=1))
    storms = [{"t": t + shift, "peak": min(60.0, CM_PER_MM * p), "rise_min": 60, "rain_mm": p}
              for t, p in chunk if p >= MIN_RAIN_MM]
    return storms, chunk[0][0], shift


def generate(scenario: str = "normal", end: datetime | None = None, days: int = C.PROFILE_DAYS,
             interval_s: int = C.EXPECTED_INTERVAL_S, seed: int = 7, rain_file: str | None = None) -> dict:
    """Returns {"scenario", "end", "storms", "readings": {manhole_id: [reading dict, ...]}}.

    rain_file: replay real hourly rainfall (e.g. data/pune_rain_2025_jun_sep.json)
    instead of made-up storms. Water levels are still SIMULATED from that rain.
    """
    if scenario not in SCENARIOS:
        raise ValueError(f"scenario must be one of {SCENARIOS}")
    end = (end or datetime.now(timezone.utc)).replace(microsecond=0)
    start = end - timedelta(days=days)
    rng = random.Random(seed)
    rain_from, shift = None, None
    if rain_file:
        storms, rain_from, shift = _rain_storms(load_rain(rain_file), start, end, days)
        if scenario == "rain_surge":
            storms.append({"t": end - timedelta(minutes=50), "peak": 85, "rise_min": 40})
    else:
        storms = _storms(rng, start, end, scenario)
    out = {}
    for mh, node in NODES.items():
        nrng = random.Random(f"{seed}-{mh}")
        depth = C.MANHOLES[mh]["depth_cm"]
        rows, seq, t = [], 0, start
        stuck_val = None
        while t <= end:
            seq += 1
            lvl = _level(t, node, storms, end, mh, scenario) + nrng.gauss(0, 0.6)
            lvl = max(0.0, min(depth - 5, lvl))
            send, missing = True, nrng.random() < 0.003
            if scenario == "sensor_fault" and mh == "MH-PN-001":
                mins_left = (end - t).total_seconds() / 60
                if mins_left < 45:
                    send = False                                    # silent
                elif mins_left < 45 + 180:
                    stuck_val = stuck_val if stuck_val is not None else round(lvl, 1)
                    lvl = stuck_val                                 # stuck sensor
                elif mins_left < 24 * 60 and nrng.random() < 0.6:
                    send = False                                    # flaky link
            if send:
                hours_from_end = (end - t).total_seconds() / 3600
                local_h = ((t + IST).hour + (t + IST).minute / 60.0)
                temp = 27 + 3 * math.sin((local_h - 9) / 24 * 2 * math.pi) + nrng.gauss(0, 0.3)
                rh = 80 - 8 * math.sin((local_h - 9) / 24 * 2 * math.pi) + nrng.gauss(0, 1.0)
                stagnant = 250 * max(0.0, 1 - hours_from_end / 72) if (scenario == "blockage" and mh == "MH-PN-002") else 0
                rows.append({
                    "device_id": node["device_id"],
                    "manhole_id": mh,
                    "seq": seq,
                    "ts": t.strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "simulated": True,
                    "scenario": scenario,
                    "rain": "real_replayed" if rain_file else "made_up",
                    "gas_raw": {   # raw ADC counts, NOT ppm; not used by DRP/SHI
                        "mq136": int(700 + stagnant * 0.8 + nrng.gauss(0, 12)),
                        "mq7": int(500 + nrng.gauss(0, 10)),
                        "mq4": int(900 + stagnant + 2 * (temp - 27) + nrng.gauss(0, 15)),
                    },
                    "gas_warm": True,
                    "water_distance_cm": None if missing else round(depth - lvl, 1),
                    "water_level_cm": None if missing else round(lvl, 1),
                    "temp_c": round(temp, 1),
                    "rh_pct": round(min(100, rh), 1),
                    "battery_v": round(4.10 - 0.3 * (1 - hours_from_end / (days * 24)) + nrng.gauss(0, 0.01), 2),
                    "rssi_dbm": int(-65 + nrng.gauss(0, 3)),
                })
            t += timedelta(seconds=interval_s)
        out[mh] = rows
    return {"scenario": scenario, "end": end, "storms": storms, "readings": out, "rain_shift": shift,
            "rain_source": None if not rain_file else {"file": rain_file, "real_rain_starting": rain_from.isoformat()}}


def to_points(rows: list[dict]) -> list:
    from .series import parse_ts
    return [(parse_ts(r["ts"]), r["water_level_cm"]) for r in rows]
