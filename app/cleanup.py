"""Switch an existing database to real data from the two nodes only (runs at start, safe to repeat).

Deletes: the demo-only manholes MH-PN-003/004 and everything linked to them, every simulated
reading / alert / methane event, and all stored DRP/SHI scores (they are recomputed from real
readings within minutes). Clears the made-up map coordinates: a manhole keeps a location only
if one of its real readings had a GPS fix. Real (simulated=false) readings are never deleted.
"""
import logging

from sqlalchemy import delete, select, text, update
from sqlalchemy.orm import Session

from .models import (Alert, Checkin, Device, Emergency, Manhole, MethaneEvent, Reading, Score, SiteVisit, Task)
from .seed import NODES, REAL_MANHOLES

log = logging.getLogger("safesewer.cleanup")


def real_data_only(db: Session) -> dict:
    counts = {}
    extra = [m for m in db.scalars(select(Manhole.id)).all() if m not in REAL_MANHOLES]

    def run(name, stmt):
        n = db.execute(stmt).rowcount or 0
        if n:
            counts[name] = counts.get(name, 0) + n

    if extra:
        run("readings", delete(Reading).where(Reading.manhole_id.in_(extra)))
        run("alerts", delete(Alert).where(Alert.manhole_id.in_(extra)))
        run("methane_events", delete(MethaneEvent).where(MethaneEvent.manhole_id.in_(extra)))
        run("scores", delete(Score).where(Score.manhole_id.in_(extra)))
        run("checkins", delete(Checkin).where(Checkin.manhole_id.in_(extra)))
        run("site_visits", delete(SiteVisit).where(SiteVisit.manhole_id.in_(extra)))
        run("tasks", delete(Task).where(Task.manhole_id.in_(extra)))
        run("emergencies", update(Emergency).where(Emergency.manhole_id.in_(extra)).values(manhole_id=None))
        run("devices", delete(Device).where(Device.manhole_id.in_(extra)))
        db.execute(update(Manhole).where(Manhole.downstream_id.in_(extra)).values(downstream_id=None))
        run("manholes", delete(Manhole).where(Manhole.id.in_(extra)))

    run("readings", delete(Reading).where(Reading.simulated.is_(True)))
    run("alerts", delete(Alert).where(Alert.simulated.is_(True)))
    run("methane_events", delete(MethaneEvent).where(MethaneEvent.simulated.is_(True)))
    sim_scores = [s.id for s in db.scalars(select(Score)).all() if (s.payload or {}).get("simulated")]
    if sim_scores:
        run("scores", delete(Score).where(Score.id.in_(sim_scores)))

    # devices are real now; links and names match the two nodes
    db.execute(update(Device).values(simulated=False))
    for mid, _, name, down in NODES:
        mh = db.get(Manhole, mid)
        if mh:
            mh.downstream_id = down
            if "(upstream)" in mh.name or "(downstream)" in mh.name:
                mh.name, mh.area = name, ""

    # map location: only from a real GPS fix
    can_null = True
    if db.bind.dialect.name == "postgresql":
        db.execute(text("ALTER TABLE manholes ALTER COLUMN lat DROP NOT NULL"))
        db.execute(text("ALTER TABLE manholes ALTER COLUMN lon DROP NOT NULL"))
    else:  # old local SQLite files cannot drop NOT NULL; leave their coordinates
        from sqlalchemy import inspect
        can_null = all(c["nullable"] for c in inspect(db.bind).get_columns("manholes") if c["name"] in ("lat", "lon"))
    for mid in REAL_MANHOLES:
        mh = db.get(Manhole, mid)
        if not mh:
            continue
        fix = db.execute(select(Reading.lat, Reading.lon).where(
            Reading.manhole_id == mid, Reading.lat.is_not(None), Reading.lon.is_not(None))
            .order_by(Reading.ts.desc()).limit(1)).first()
        if fix:
            mh.lat, mh.lon = fix.lat, fix.lon
        elif can_null:
            mh.lat, mh.lon = None, None

    db.commit()
    if counts:
        log.warning("Cleaned up to real data only: %s", counts)
    return counts
