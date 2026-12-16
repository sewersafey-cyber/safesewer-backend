"""Small helpers for water-level time series.

A series is a list of (datetime_utc, level_cm or None), sorted by time.
level_cm = water height above the manhole bottom (bigger = more water).
None means the sensor failed to read (the contract sends null, never 0).
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from typing import Iterable, Optional

Point = tuple[datetime, Optional[float]]


def parse_ts(s: str) -> datetime:
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    dt = datetime.fromisoformat(s)
    return dt if dt.tzinfo else dt.replace(tzinfo=timezone.utc)


def iso(dt: Optional[datetime]) -> Optional[str]:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def clean(points: Iterable[Point]) -> list[Point]:
    """Sort by time and drop duplicate timestamps (keeps the first)."""
    out, seen = [], set()
    for t, v in sorted(points, key=lambda p: p[0]):
        if t in seen:
            continue
        seen.add(t)
        out.append((t, v))
    return out


def valid(points: Iterable[Point]) -> list[tuple[datetime, float]]:
    return [(t, v) for t, v in points if v is not None]


def window(points: list[Point], start: datetime, end: datetime) -> list[Point]:
    return [p for p in points if start <= p[0] <= end]


def percentile(values: list[float], pct: float) -> Optional[float]:
    if not values:
        return None
    s = sorted(values)
    k = (len(s) - 1) * pct / 100.0
    lo, hi = int(k), min(int(k) + 1, len(s) - 1)
    return s[lo] + (s[hi] - s[lo]) * (k - lo)


def median(values: list[float]) -> Optional[float]:
    return percentile(values, 50)


def clamp(x: float, lo: float = 0.0, hi: float = 1.0) -> float:
    return max(lo, min(hi, x))


def minutes(a: datetime, b: datetime) -> float:
    return (b - a).total_seconds() / 60.0


def level_at_end(points: list[Point], end: datetime, span_min: float = 5) -> Optional[float]:
    """Median level over the last few minutes (smooths out one noisy ping)."""
    vals = [v for t, v in valid(points) if end - timedelta(minutes=span_min) <= t <= end]
    return median(vals)


def typical_interval_s(points: list[Point], fallback: float) -> float:
    """Median gap between consecutive valid readings (robust to a few missing ones)."""
    ts = [t for t, _ in valid(points)]
    gaps = [(b - a).total_seconds() for a, b in zip(ts, ts[1:]) if (b - a).total_seconds() > 0]
    return median(gaps) if len(gaps) >= 10 else fallback
