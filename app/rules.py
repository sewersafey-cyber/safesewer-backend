"""Fixed, rule-based alert checks. No learning. See config.py for limits."""
from datetime import timedelta
from statistics import median

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import config as C
from .models import Alert, Manhole, MethaneEvent, Reading, Worker, utcnow
from .notify import send_sms
from . import visits

GASES = ("mq136", "mq7", "mq4")


def gas_baseline(db: Session, manhole_id: str) -> dict[str, int | None]:
    """Median of the first warm readings for this manhole."""
    rows = db.scalars(
        select(Reading)
        .where(Reading.manhole_id == manhole_id, Reading.gas_warm.is_(True))
        .order_by(Reading.ts)
        .limit(C.BASELINE_READINGS)
    ).all()
    out = {}
    for g in GASES:
        vals = [getattr(r, g) for r in rows if getattr(r, g) is not None]
        out[g] = int(median(vals)) if len(vals) >= 3 else None
    return out


def _level(value: float, limits: tuple[float, float]) -> str | None:
    if value >= limits[1]:
        return "danger"
    if value >= limits[0]:
        return "warning"
    return None


def evaluate(db: Session, r: Reading, mh: Manhole) -> list[tuple[str, str, str, str | None]]:
    """Return list of (type, level, detail, sensor) that are currently true."""
    found: list[tuple[str, str, str, str | None]] = []

    gas_level = None
    if r.gas_warm:
        base = gas_baseline(db, mh.id)
        parts, worst, worst_rise = [], None, -1
        for g in GASES:
            v, b = getattr(r, g), base[g]
            if v is None or b is None:
                continue
            lvl = _level(v - b, C.GAS_RISE_LIMITS[g])
            if lvl:
                parts.append(f"{g} raw {v} vs baseline {b}")
                if v - b > worst_rise:
                    worst, worst_rise = g, v - b
                gas_level = "danger" if "danger" in (lvl, gas_level) else "warning"
        if gas_level:
            found.append(("gas_rise", gas_level, "; ".join(parts) + " (trend only, not ppm)", worst))

    stagnant = False
    if r.water_level_cm is not None:
        frac = r.water_level_cm / mh.depth_cm
        lvl = _level(frac, C.WATER_LIMITS)
        if lvl:
            found.append(("water_rise", lvl, f"water {r.water_level_cm:.0f} cm of {mh.depth_cm:.0f} cm", "ultrasonic"))
        if frac >= C.STAGNANT_MIN_LEVEL_FRAC:
            since = r.ts - timedelta(minutes=C.settings.stagnant_window_min)
            window = db.scalars(
                select(Reading.water_level_cm).where(
                    Reading.manhole_id == mh.id, Reading.ts >= since, Reading.ts <= r.ts,
                    Reading.water_level_cm.is_not(None))
            ).all()
            oldest = db.scalar(select(Reading.ts).where(Reading.manhole_id == mh.id).order_by(Reading.ts).limit(1))
            if window and oldest and oldest <= since and max(window) - min(window) < C.STAGNANT_MAX_CHANGE_CM:
                stagnant = True
                found.append(("water_stagnant", "warning",
                              f"water ~{r.water_level_cm:.0f} cm, not draining for {C.settings.stagnant_window_min} min", "ultrasonic"))

    if stagnant and gas_level:
        found.append(("gas_and_stagnant", "danger", "gas trend rising while water is not draining", None))

    # A gas sensor stuck at its maximum can mean very high gas: always danger, warm or not.
    sat = [g for g in GASES if (r.health or {}).get(g) == "saturated"]
    if sat:
        found.append(("gas_sensor_saturated", "danger",
                      f"{', '.join(sat)} reading at maximum: possible very high gas, or sensor fault", sat[0]))

    if r.battery_v is not None and r.battery_v < C.LOW_BATTERY_V:
        found.append(("low_battery", "info", f"battery {r.battery_v:.2f} V", "battery"))
    return found


def message_for(a: Alert, mh: Manhole) -> str:
    return f"SafeSewer {a.level.upper()}: {a.type.replace('_', ' ')} at {mh.name} ({mh.id}). {C.SAFETY_FOOTER}"


def apply(db: Session, r: Reading, mh: Manhole) -> list[Alert]:
    """Open new alerts (deduplicated) and close ones that cleared. Returns new alerts."""
    current = evaluate(db, r, mh)
    current_types = {c[0] for c in current}
    open_alerts = db.scalars(select(Alert).where(Alert.manhole_id == mh.id, Alert.status != "closed",
                                                 Alert.type.notin_(("device_offline", "worker_overdue")))).all()
    open_by_type = {a.type: a for a in open_alerts}

    new: list[Alert] = []
    for t, lvl, detail, sensor in current:
        existing = open_by_type.get(t)
        if existing and (existing.level == lvl or existing.level == "danger"):
            continue  # same level, or keep the danger alert open until it clears
        if existing:
            existing.status, existing.closed_at = "closed", utcnow()
        a = Alert(manhole_id=mh.id, type=t, level=lvl, detail=detail, sensor=sensor, simulated=r.simulated,
                  created_at=utcnow())
        db.add(a)
        db.flush()
        new.append(a)
        if lvl in ("warning", "danger"):
            notify_alert(db, a, mh)

    closed_any = False
    for t, a in open_by_type.items():
        if t not in current_types:
            a.status, a.closed_at = "closed", utcnow()
            closed_any = closed_any or a.level in ("warning", "danger")
    visits.all_clear_if_needed(db, mh.id, closed_any)

    track_methane(db, r, mh)
    return new


def notify_alert(db: Session, a: Alert, mh: Manhole) -> None:
    """Supervisor gets the full message. Cleaners checked in at this manhole get a short plain one.
    On danger, other cleaners get the full message too."""
    on_site = visits.on_site_phones(db, mh.id)
    for p in on_site:
        send_sms(db, p, visits.cleaner_alert_text(a), alert_pk=a.pk)
    phones = {C.settings.supervisor_phone}
    if a.level == "danger":
        phones |= {w.phone for w in db.scalars(select(Worker)).all()}
    for p in phones - on_site:
        send_sms(db, p, message_for(a, mh), alert_pk=a.pk)


def track_methane(db: Session, r: Reading, mh: Manhole) -> None:
    if not r.gas_warm or r.mq4 is None:
        return
    b = gas_baseline(db, mh.id)["mq4"]
    if b is None:
        return
    ev = db.scalar(select(MethaneEvent).where(MethaneEvent.manhole_id == mh.id, MethaneEvent.ended_at.is_(None)))
    high = r.mq4 - b >= C.METHANE_EVENT_RISE
    if high and not ev:
        db.add(MethaneEvent(manhole_id=mh.id, started_at=r.ts, peak_mq4_raw=r.mq4, baseline_mq4_raw=b,
                            simulated=r.simulated))
    elif high and ev:
        ev.peak_mq4_raw = max(ev.peak_mq4_raw, r.mq4)
    elif not high and ev:
        ev.ended_at = r.ts


def check_offline(db: Session) -> None:
    """Open/close device_offline alerts based on last_seen."""
    from .models import Device
    now = utcnow()
    for d in db.scalars(select(Device)).all():
        open_a = db.scalar(select(Alert).where(Alert.manhole_id == d.manhole_id, Alert.type == "device_offline",
                                               Alert.status != "closed"))
        offline = d.last_seen is None or (now - d.last_seen).total_seconds() > C.settings.offline_after_s
        if offline and not open_a and d.last_seen is not None:
            a = Alert(manhole_id=d.manhole_id, type="device_offline", level="warning",
                      detail=f"{d.id} not heard from since {d.last_seen.isoformat()}Z", simulated=d.simulated)
            db.add(a)
            db.flush()
            notify_alert(db, a, db.get(Manhole, d.manhole_id))
        elif not offline and open_a:
            open_a.status, open_a.closed_at = "closed", now
            visits.all_clear_if_needed(db, d.manhole_id, True)
    db.commit()
