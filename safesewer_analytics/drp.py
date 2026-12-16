"""DRP - Drainage Recovery Profiling.

Plain idea: after water rises (rain, sudden inflow), how long does THIS manhole
take to drain back to its own normal level? Compare that with how long it
usually takes. Slower than usual can mean a partial blockage downstream.

Method (from SafeSewer.pdf section 3, with small, documented choices):
  1. Normal level  = 40th percentile of the manhole's last 14 days.
  2. Event         = level goes more than 15 cm above normal.
  3. Recovered     = level back within normal + 5 cm AND stays there 10 min.
  4. Recovery time = minutes from the PEAK (or, if hourly rain data is given,
     from when the rain stopped) to the moment it got back in band.
     (We start at the peak, not the start of the rise, because how long the
     rain lasted changes the rise but says nothing about the drain.)
  5. Usual time    = median recovery of past events of similar size
                     (rise within +/-40 %); falls back to all past events.
  6. R   = this recovery / usual recovery
     DRP = 100 * clamp((R - 1) / (R_CRITICAL - 1), 0, 1)
  If the water has not drained yet we do NOT invent a recovery time: the event
  is "not_recovered" and R is a lower bound (elapsed / usual).

DRP 50 means "halfway between usual and the 3x comparison limit". It is NOT
a 50 % chance of blockage.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Optional

from . import config as C
from .series import Point, valid, percentile, median, clamp, minutes, iso


@dataclass
class Event:
    start: datetime
    peak_at: datetime
    peak_cm: float
    baseline_cm: float
    recovered_at: Optional[datetime] = None
    last_seen: Optional[datetime] = None
    had_gap: bool = False
    drain_from: Optional[datetime] = None   # end of rain if known, else the peak
    rain_mm: Optional[float] = None
    still_raining: bool = False
    # filled by scoring
    usual_recovery_min: Optional[float] = None
    ratio: Optional[float] = None
    drp: Optional[float] = None
    drp_status: str = "not_scored"
    compared_with: int = 0

    @property
    def rise_cm(self) -> float:
        return self.peak_cm - self.baseline_cm

    @property
    def status(self) -> str:
        return "recovered" if self.recovered_at else "not_recovered"

    @property
    def recovery_min(self) -> Optional[float]:
        return max(0.0, minutes(self.t0, self.recovered_at)) if self.recovered_at else None

    @property
    def t0(self) -> datetime:
        return self.drain_from or self.peak_at

    @property
    def elapsed_min(self) -> float:
        end = self.recovered_at or self.last_seen or self.peak_at
        return max(0.0, minutes(self.t0, end))

    def to_dict(self) -> dict:
        return {
            "start": iso(self.start),
            "peak_at": iso(self.peak_at),
            "peak_level_cm": round(self.peak_cm, 1),
            "baseline_level_cm": round(self.baseline_cm, 1),
            "rise_cm": round(self.rise_cm, 1),
            "recovery_status": self.status,
            "recovered_at": iso(self.recovered_at),
            "recovery_min": _r(self.recovery_min, 1),
            "elapsed_since_peak_min": round(self.elapsed_min, 1),
            "usual_recovery_min": _r(self.usual_recovery_min, 1),
            "recovery_ratio": _r(self.ratio, 2),
            "ratio_is_lower_bound": self.status == "not_recovered",
            "drp": _r(self.drp, 1),
            "drp_status": self.drp_status,
            "compared_with_events": self.compared_with,
            "had_data_gap": self.had_gap,
            "drain_timed_from": "rain_end" if self.drain_from else "peak",
            "drain_timed_from_at": iso(self.t0),
            "rain_mm": _r(self.rain_mm, 1),
            "still_raining": self.still_raining,
        }


def _r(x: Optional[float], nd: int) -> Optional[float]:
    return None if x is None else round(x, nd)


def baseline_level(points: list[Point]) -> Optional[float]:
    return percentile([v for _, v in valid(points)], C.BASELINE_PERCENTILE)


def detect_events(points: list[Point], baseline: float) -> list[Event]:
    """Walk the series once and cut it into rise-and-drain events."""
    trigger = baseline + C.EVENT_RISE_CM
    band = baseline + C.RECOVERY_TOLERANCE_CM
    events: list[Event] = []
    ev: Optional[Event] = None
    last_in_band: Optional[datetime] = None
    candidate: Optional[datetime] = None   # first time back in band
    prev_t: Optional[datetime] = None
    from .series import typical_interval_s
    step_min = typical_interval_s(points, C.EXPECTED_INTERVAL_S) / 60.0

    for t, v in valid(points):
        gap = prev_t is not None and minutes(prev_t, t) > max(30, 3 * step_min)
        prev_t = t
        if ev is None:
            if v <= band:
                last_in_band = t
            if v > trigger:
                # Merge with the previous event if it ended only moments ago
                if events and events[-1].recovered_at and minutes(events[-1].recovered_at, t) < C.MIN_EVENT_GAP_MIN:
                    ev = events.pop()
                    ev.recovered_at = None
                else:
                    ev = Event(start=last_in_band or t, peak_at=t, peak_cm=v, baseline_cm=baseline)
                candidate = None
            continue

        # inside an event
        ev.last_seen = t
        ev.had_gap = ev.had_gap or gap
        if v > ev.peak_cm:
            ev.peak_cm, ev.peak_at = v, t
            candidate = None
        if v <= band:
            if candidate is None:
                candidate = t
            elif minutes(candidate, t) >= C.RECOVERY_PERSIST_MIN:   # with 10-min readings: the next reading
                ev.recovered_at = candidate
                events.append(ev)
                ev, candidate, last_in_band = None, None, t
        else:
            candidate = None

    if ev is not None:            # data ended before it drained
        events.append(ev)
    return events


def score_event(ev: Event, history: list[Event]) -> Event:
    """Compare one event with earlier, fully recovered events at the same manhole."""
    past = [e for e in history if e.recovered_at and e.peak_at < ev.peak_at]
    similar = [e for e in past if abs(e.rise_cm - ev.rise_cm) <= C.SIMILAR_RISE_FRACTION * ev.rise_cm]
    pool = similar if len(similar) >= C.MIN_HISTORY_EVENTS else past
    if ev.still_raining:
        ev.drp_status = "still_raining"     # can't judge the drain while rain keeps coming
        return ev
    if len(pool) < C.MIN_HISTORY_EVENTS:
        ev.drp_status = "insufficient_history"
        ev.compared_with = len(pool)
        return ev
    usual = median([e.recovery_min for e in pool])
    if not usual or usual <= 0:
        ev.drp_status = "insufficient_history"
        return ev
    took = ev.recovery_min if ev.recovered_at else ev.elapsed_min
    ev.usual_recovery_min = usual
    ev.ratio = took / usual
    ev.drp = 100.0 * clamp((ev.ratio - 1.0) / (C.R_CRITICAL - 1.0))
    ev.compared_with = len(pool)
    ev.drp_status = "similar_events" if pool is similar else "all_past_events"
    return ev


def attach_rain(events: list[Event], rain: list[tuple[datetime, float]], points: list[Point]) -> None:
    """With hourly rain, time the drain from when the rain STOPPED, not from the peak.
    Otherwise a long shower looks like a slow drain (PDF: compare similar rainfall)."""
    for ev in events:
        end = ev.recovered_at or ev.last_seen or ev.peak_at
        hrs = [(t, p) for t, p in rain if p >= C.RAIN_MIN_MM and ev.start - timedelta(hours=1) <= t < end]
        ev.rain_mm = sum(p for _, p in hrs)
        if hrs:
            rain_end = max(t for t, _ in hrs) + timedelta(hours=1)
            ev.still_raining = ev.recovered_at is None and rain_end >= end
            if not ev.still_raining:
                ev.drain_from = max(ev.peak_at, min(rain_end, end))


def run_drp(points: list[Point], rain: Optional[list[tuple[datetime, float]]] = None) -> dict:
    """Profile one manhole. `points` should cover PROFILE_DAYS of history.
    `rain` (optional): hourly [(hour_start_utc, mm)] for the area."""
    base = baseline_level(points)
    if base is None:
        return {"status": "insufficient_data", "baseline_level_cm": None, "events": [], "latest_event": None, "score": None}
    events = detect_events(points, base)
    if rain:
        attach_rain(events, rain, points)
    for i, ev in enumerate(events):
        score_event(ev, events[:i])
    latest = events[-1] if events else None
    if latest is None:
        status, score = "no_event", None
    elif latest.drp is None:
        status, score = latest.drp_status, None
    else:
        status, score = "ok", latest.drp
    return {
        "status": status,
        "score": _r(score, 1),
        "baseline_level_cm": round(base, 1),
        "latest_event": latest.to_dict() if latest else None,
        "events": events,   # Event objects; serialise with .to_dict()
    }
