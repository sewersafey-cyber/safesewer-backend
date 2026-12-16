"""Simple, explainable analytics. No AI. Methane values are raw MQ-4 trends, never ppm."""
from datetime import datetime, timedelta
from statistics import mean, median

from sqlalchemy import func, select
from sqlalchemy.orm import Session

from .config import LOW_BATTERY_V as C_LOW_BATTERY_V
from .config import SAFETY_FOOTER, WATER_LIMITS
from .models import Alert, Device, Manhole, MethaneEvent, Reading, utcnow
from .rules import gas_baseline

LEVEL_CHANGE_CM = 10.0
GAS_CHANGE_RAW = 200


def first_change(db: Session, window_min: int = 60) -> dict:
    """Which manhole changed first in the recent window (earliest clear change from its own start)."""
    end = utcnow()
    since = end - timedelta(minutes=window_min)
    out = []
    mhs = db.scalars(select(Manhole)).all()
    for mh in mhs:
        rows = db.scalars(select(Reading).where(Reading.manhole_id == mh.id, Reading.ts >= since)
                          .order_by(Reading.ts)).all()
        if len(rows) < 6:
            continue
        head = rows[:5]
        lvls = [r.water_level_cm for r in head if r.water_level_cm is not None]
        base_lvl = median(lvls) if lvls else None
        base_gas = {g: median([getattr(r, g) for r in head if getattr(r, g) is not None] or [0])
                    for g in ("mq136", "mq7", "mq4")}
        hit = None
        for r in rows[5:]:
            if base_lvl is not None and r.water_level_cm is not None and abs(r.water_level_cm - base_lvl) >= LEVEL_CHANGE_CM:
                hit = (r.ts, "water_level", round(r.water_level_cm - base_lvl, 1), "cm")
                break
            if r.gas_warm:
                g = next((g for g in base_gas if getattr(r, g) is not None and getattr(r, g) - base_gas[g] >= GAS_CHANGE_RAW), None)
                if g:
                    hit = (r.ts, g, int(getattr(r, g) - base_gas[g]), "raw_adc")
                    break
        out.append({"manhole_id": mh.id, "first_change_at": iso(hit[0]) if hit else None,
                    "metric": hit[1] if hit else None, "delta": hit[2] if hit else None,
                    "unit": hit[3] if hit else None, "simulated": any(r.simulated for r in rows)})
    changed = sorted([o for o in out if o["first_change_at"]], key=lambda o: o["first_change_at"])
    return {
        "event_window": {"from": iso(since), "to": iso(end)},
        "first": changed[0]["manhole_id"] if changed else None,
        "order": changed + [o for o in out if not o["first_change_at"]],
        "links": [{"from": m.id, "to": m.downstream_id} for m in mhs if m.downstream_id],
        "note": "Shows which manhole changed first. It is a clue for where to inspect, not proof of the cause.",
    }


def methane_hotspots(db: Session, hours: int = 24) -> dict:
    since = utcnow() - timedelta(hours=hours)
    ranking = []
    for mh in db.scalars(select(Manhole)).all():
        base = gas_baseline(db, mh.id)["mq4"]
        vals = db.scalars(select(Reading.mq4).where(Reading.manhole_id == mh.id, Reading.ts >= since,
                                                    Reading.gas_warm.is_(True), Reading.mq4.is_not(None))).all()
        events = db.scalar(select(func.count()).select_from(MethaneEvent)
                           .where(MethaneEvent.manhole_id == mh.id, MethaneEvent.started_at >= since)) or 0
        if not vals or base is None:
            continue
        ranking.append({"manhole_id": mh.id, "mean_rise_raw": round(mean(vals) - base, 1),
                        "max_rise_raw": max(vals) - base, "events": events, "baseline_raw": base,
                        "simulated": bool(db.scalar(select(Device.simulated).where(Device.manhole_id == mh.id)))})
    ranking.sort(key=lambda x: (x["events"], x["mean_rise_raw"]), reverse=True)
    for i, r in enumerate(ranking, 1):
        r["rank"] = i
    return {"hours": hours, "ranking": ranking,
            "note": "Indicative only. Raw MQ-4 sensor trend (ADC counts), not methane concentration. "
                    "Confirm hotspots with a calibrated methane instrument."}


def _interval_stats(db: Session, mh: Manhole, a: datetime, b: datetime) -> dict:
    from datetime import timezone

    from safesewer_analytics.drp import baseline_level, detect_events
    rows = db.scalars(select(Reading).where(Reading.manhole_id == mh.id, Reading.ts >= a, Reading.ts < b)
                      .order_by(Reading.ts)).all()
    lv = [(r.ts, r.water_level_cm) for r in rows if r.water_level_cm is not None]

    def avg(field):
        v = [getattr(r, field) for r in rows if getattr(r, field) is not None and r.gas_warm]
        return round(mean(v), 1) if v else None
    warn_cm = WATER_LIMITS[0] * mh.depth_cm
    mins_above = 0.0
    for (t1, l1), (t2, _) in zip(lv, lv[1:]):
        if l1 >= warn_cm:
            mins_above += min((t2 - t1).total_seconds(), 300) / 60
    # recovery events, using the normal level learned from the 14 days before the interval
    hist = db.execute(select(Reading.ts, Reading.water_level_cm).where(
        Reading.manhole_id == mh.id, Reading.ts >= a - timedelta(days=14), Reading.ts < a)).all()
    utc = lambda t: t.replace(tzinfo=timezone.utc)
    base = baseline_level([(utc(t), v) for t, v in hist]) if hist else None
    if base is None and lv:
        base = baseline_level([(utc(t), v) for t, v in lv])
    events = detect_events([(utc(r.ts), r.water_level_cm) for r in rows], base) if base is not None else []
    rec = [e.recovery_min for e in events if e.recovery_min is not None]
    return {"from": iso(a), "to": iso(b), "readings": len(rows),
            "water_level_avg_cm": round(mean(v for _, v in lv), 1) if lv else None,
            "water_level_peak_cm": round(max(v for _, v in lv), 1) if lv else None,
            "minutes_above_warning": round(mins_above, 1),
            "recovery_events": len(events),
            "recovery_min_avg": round(mean(rec), 1) if rec else None,
            "recovery_not_achieved": sum(1 for e in events if e.recovered_at is None),
            "mq136_avg_raw": avg("mq136"), "mq7_avg_raw": avg("mq7"), "mq4_avg_raw": avg("mq4")}


def compare(db: Session, mh: Manhole, before: tuple[datetime, datetime], after: tuple[datetime, datetime]) -> dict:
    return {"manhole_id": mh.id, "before": _interval_stats(db, mh, *before), "after": _interval_stats(db, mh, *after),
            "note": "Gas values are raw sensor trends, not ppm."}


def suggestions(db: Session, manhole_id: str) -> dict:
    """Plain rule-based suggestions. A person decides; nothing is automatic."""
    week = utcnow() - timedelta(days=7)
    alerts = db.scalars(select(Alert).where(Alert.manhole_id == manhole_id, Alert.created_at >= week)).all()
    count = lambda t: sum(1 for a in alerts if a.type == t)
    events = db.scalar(select(func.count()).select_from(MethaneEvent)
                       .where(MethaneEvent.manhole_id == manhole_id, MethaneEvent.started_at >= week)) or 0
    dev = db.scalar(select(Device).where(Device.manhole_id == manhole_id))
    s = []
    if count("water_stagnant") or count("gas_and_stagnant"):
        s.append({"key": "suggest.desilt", "text": "Water is not draining. Schedule a blockage check and mechanical desilting/jetting."})
    if count("water_rise") >= 2:
        s.append({"key": "suggest.capacity", "text": "Water rose high more than once this week. Check this line and the downstream manhole."})
    if count("gas_rise") >= 1 or events >= 2:
        s.append({"key": "suggest.ventilate", "text": "Gas trend rose. Plan forced ventilation and a check with a calibrated multi-gas detector before any work."})
    if events >= 2:
        s.append({"key": "suggest.methane_followup", "text": "Repeated methane-sensor events. Consider a follow-up survey with a calibrated methane instrument."})
    if dev and dev.battery_v is not None and dev.battery_v < C_LOW_BATTERY_V + 0.2:
        s.append({"key": "suggest.battery", "text": f"Device battery is low ({dev.battery_v:.2f} V). Plan a battery swap."})
    if dev and dev.missed_readings > 10:
        s.append({"key": "suggest.connectivity", "text": "Many readings were missed. Check WiFi signal and power at the device."})
    if not s:
        s.append({"key": "suggest.none", "text": "No issues found by the rules this week. Keep routine inspection."})
    return {"manhole_id": manhole_id, "suggestions": s, "safety": SAFETY_FOOTER,
            "note": "Rule-based suggestions to help planning. Not an instruction to enter."}


def iso(dt: datetime | None) -> str | None:
    return dt.isoformat(timespec="seconds") + "Z" if dt else None
