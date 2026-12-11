"""Build the body for POST /api/v1/manholes/{id}/scores (proposed shape, see SCORES_CONTRACT.md)."""
from __future__ import annotations

from datetime import datetime, timedelta
from typing import Optional

from . import config as C
from .drp import run_drp
from .series import Point, clean, window, iso
from .shi import compute_shi

DISCLAIMER = ("SHI and DRP describe drainage condition for maintenance planning only. "
              "They do not say whether it is safe to enter a manhole. Do not enter. "
              "Follow your supervisor and use a certified gas detector.")


def manhole_settings(manhole_id: str) -> dict:
    return C.MANHOLES.get(manhole_id, C.DEFAULT_MANHOLE)


def compute_scores(manhole_id: str, points: list[Point], now: datetime,
                   simulated: bool, previous_shi: Optional[float] = None,
                   rain: Optional[list] = None) -> dict:
    """rain: optional hourly [(datetime_utc, mm)] for the area (e.g. from Open-Meteo)."""
    cfg = manhole_settings(manhole_id)
    pts = window(clean(points), now - timedelta(days=C.PROFILE_DAYS), now)
    drp = run_drp(pts, rain)
    shi = compute_shi(pts, drp["events"], drp["baseline_level_cm"], now, cfg["overflow_cm"])

    events = drp.pop("events")
    drp["recent_events"] = [e.to_dict() for e in events if e.peak_at >= now - timedelta(days=7)]
    if shi["score"] is not None and previous_shi is not None:
        shi["change_since_last"] = round(shi["score"] - previous_shi, 1)

    return {
        "manhole_id": manhole_id,
        "computed_at": iso(now),
        "method_version": C.METHOD_VERSION,
        "simulated": simulated,
        "rain_aware": bool(rain),
        "window": {"from": iso(now - timedelta(days=C.PROFILE_DAYS)), "to": iso(now)},
        "drp": drp,
        "shi": shi,
        "disclaimer_key": "scores.not_a_safety_signal",
        "disclaimer": DISCLAIMER,
    }
