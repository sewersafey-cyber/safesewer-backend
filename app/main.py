import asyncio
import csv
import io
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Body, Depends, FastAPI, Header, HTTPException, Query
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import analytics, rules
from .analytics import iso
from .config import SAFETY_FOOTER, settings
from .db import Base, SessionLocal, engine, get_db
from .ingest import IngestError, ReadingIn, ingest
from .models import (Alert, AlertDelivery, AuditLog, Checkin, Device, Emergency, Manhole, MethaneEvent, Reading,
                     Score, Task, Worker, utcnow)
from .notify import send_sms
from .seed import seed
from .simulator import sim

logging.basicConfig(level=logging.INFO)


async def offline_watch():
    while True:
        await asyncio.sleep(30)
        with SessionLocal() as db:
            rules.check_offline(db)


@asynccontextmanager
async def lifespan(app: FastAPI):
    Base.metadata.create_all(engine)
    with SessionLocal() as db:
        seed(db)
    tasks = [asyncio.create_task(offline_watch())]
    if settings.sim_enabled:
        tasks.append(asyncio.create_task(sim.run(settings.sim_interval_s)))
    yield
    for t in tasks:
        t.cancel()


app = FastAPI(title="SafeSewer API", version="0.2.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
api = APIRouter(prefix="/api/v1")


def audit(db: Session, actor: str, action: str, target: str = "", **detail):
    db.add(AuditLog(actor=actor, action=action, target=target, detail=detail))


def to_naive_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


# ---------- serializers ----------
def alert_out(a: Alert) -> dict:
    return {"id": f"AL-{a.pk:06d}", "manhole_id": a.manhole_id, "type": a.type, "level": a.level,
            "message_key": f"alert.{a.type}.{a.level}", "detail": a.detail, "simulated": a.simulated,
            "created_at": iso(a.created_at), "status": a.status, "acknowledged_by": a.acknowledged_by,
            "safety": SAFETY_FOOTER}


def reading_out(r: Reading | None) -> dict | None:
    if not r:
        return None
    return {"ts": iso(r.ts), "device_id": r.device_id, "simulated": r.simulated, "seq": r.seq,
            "gas_raw": {"mq136": r.mq136, "mq7": r.mq7, "mq4": r.mq4}, "gas_warm": r.gas_warm,
            "water_distance_cm": r.water_distance_cm, "water_level_cm": r.water_level_cm,
            "temp_c": r.temp_c, "rh_pct": r.rh_pct, "battery_v": r.battery_v, "rssi_dbm": r.rssi_dbm}


def latest_score(db: Session, mh_id: str) -> dict | None:
    s = db.scalar(select(Score).where(Score.manhole_id == mh_id).order_by(Score.id.desc()).limit(1))
    return s.payload if s else None


def manhole_out(db: Session, mh: Manhole) -> dict:
    last = db.scalar(select(Reading).where(Reading.manhole_id == mh.id).order_by(Reading.ts.desc()).limit(1))
    open_alerts = db.scalars(select(Alert).where(Alert.manhole_id == mh.id, Alert.status != "closed")).all()
    status = "normal"
    if any(a.level == "danger" for a in open_alerts):
        status = "danger"
    elif any(a.level == "warning" for a in open_alerts):
        status = "warning"
    dev = db.scalar(select(Device).where(Device.manhole_id == mh.id))
    return {"id": mh.id, "name": mh.name, "lat": mh.lat, "lon": mh.lon, "depth_cm": mh.depth_cm,
            "downstream_id": mh.downstream_id, "device_id": dev.id if dev else None,
            "simulated": bool(dev and dev.simulated), "status": status, "open_alerts": len(open_alerts),
            "latest": reading_out(last), "scores": latest_score(db, mh.id)}


def get_mh(db: Session, mh_id: str) -> Manhole:
    mh = db.get(Manhole, mh_id)
    if not mh:
        raise HTTPException(404, f"unknown manhole {mh_id}")
    return mh


# ---------- readings ----------
@api.post("/readings")
def post_reading(p: ReadingIn, db: Session = Depends(get_db), x_device_key: str | None = Header(None)):
    if settings.device_key_map().get(p.device_id) != x_device_key:
        raise HTTPException(401, "bad device key")
    try:
        r, new = ingest(db, p)
    except IngestError as e:
        raise HTTPException(e.status, e.msg)
    open_alerts = [] if r is None else db.scalars(
        select(Alert).where(Alert.manhole_id == r.manhole_id, Alert.status == "open")).all()
    return {"ok": True, "duplicate": r is None, "alerts": [alert_out(a) for a in open_alerts]}


# ---------- manholes ----------
@api.get("/manholes")
def list_manholes(db: Session = Depends(get_db)):
    return [manhole_out(db, m) for m in db.scalars(select(Manhole).order_by(Manhole.id)).all()]


@api.get("/manholes/{mh_id}")
def get_manhole(mh_id: str, db: Session = Depends(get_db)):
    return manhole_out(db, get_mh(db, mh_id))


@api.get("/manholes/{mh_id}/readings")
def manhole_readings(mh_id: str, start: datetime | None = Query(None, alias="from"),
                     end: datetime | None = Query(None, alias="to"), limit: int = 2000,
                     db: Session = Depends(get_db)):
    get_mh(db, mh_id)
    end_ = to_naive_utc(end) or utcnow()
    start_ = to_naive_utc(start) or end_ - timedelta(hours=1)
    rows = db.scalars(select(Reading).where(Reading.manhole_id == mh_id, Reading.ts >= start_, Reading.ts <= end_)
                      .order_by(Reading.ts.desc()).limit(min(limit, 20000))).all()
    return [reading_out(r) for r in reversed(rows)]


@api.get("/manholes/{mh_id}/water-level")
def water_level(mh_id: str, start: datetime | None = Query(None, alias="from"),
                end: datetime | None = Query(None, alias="to"), db: Session = Depends(get_db)):
    """For the DRP/SHI module. Failed readings are kept as null (gaps matter)."""
    mh = get_mh(db, mh_id)
    end_ = to_naive_utc(end) or utcnow()
    start_ = to_naive_utc(start) or end_ - timedelta(days=14)
    rows = db.execute(select(Reading.ts, Reading.water_level_cm, Reading.simulated)
                      .where(Reading.manhole_id == mh_id, Reading.ts >= start_, Reading.ts <= end_)
                      .order_by(Reading.ts)).all()
    return {"manhole_id": mh.id, "depth_cm": mh.depth_cm, "simulated": any(r.simulated for r in rows),
            "points": [{"ts": iso(r.ts), "level_cm": r.water_level_cm} for r in rows]}


@api.post("/manholes/{mh_id}/scores")
def post_scores(mh_id: str, payload: dict = Body(...), db: Session = Depends(get_db)):
    get_mh(db, mh_id)
    db.add(Score(manhole_id=mh_id, payload=payload))
    audit(db, "drp_shi_module", "scores_posted", mh_id)
    db.commit()
    return {"ok": True}


@api.get("/manholes/{mh_id}/scores")
def get_scores(mh_id: str, db: Session = Depends(get_db)):
    get_mh(db, mh_id)
    s = latest_score(db, mh_id)
    if s is None:
        raise HTTPException(404, "no scores yet")
    return s


# ---------- alerts ----------
@api.get("/alerts")
def list_alerts(status: str | None = None, manhole_id: str | None = None, limit: int = 200,
                db: Session = Depends(get_db)):
    q = select(Alert).order_by(Alert.pk.desc()).limit(limit)
    if status == "open":
        q = q.where(Alert.status != "closed")  # open + acknowledged but not cleared
    elif status:
        q = q.where(Alert.status == status)
    if manhole_id:
        q = q.where(Alert.manhole_id == manhole_id)
    return [alert_out(a) for a in db.scalars(q).all()]


class AckIn(BaseModel):
    by: str


def parse_alert_id(alert_id: str) -> int:
    try:
        return int(alert_id.removeprefix("AL-"))
    except ValueError:
        raise HTTPException(404, "bad alert id")


@api.post("/alerts/{alert_id}/ack")
def ack_alert(alert_id: str, body: AckIn, db: Session = Depends(get_db)):
    a = db.get(Alert, parse_alert_id(alert_id))
    if not a:
        raise HTTPException(404, "unknown alert")
    if a.status == "open":
        a.status, a.acknowledged_by, a.acknowledged_at = "acknowledged", body.by, utcnow()
    audit(db, body.by, "alert_ack", alert_id)
    db.commit()
    return alert_out(a)


# ---------- workers, tasks, check-ins, emergency ----------
@api.get("/workers/{worker_id}")
def get_worker(worker_id: str, db: Session = Depends(get_db)):
    w = db.get(Worker, worker_id)
    if not w:
        raise HTTPException(404, "unknown worker")
    return {"id": w.id, "name": w.name, "phone": w.phone, "lang": w.lang, "supervisor_phone": w.supervisor_phone}


class PushIn(BaseModel):
    push_token: str
    provider: Literal["fcm"] = "fcm"


@api.post("/workers/{worker_id}/push-token")
def push_token(worker_id: str, body: PushIn, db: Session = Depends(get_db)):
    w = db.get(Worker, worker_id)
    if not w:
        raise HTTPException(404, "unknown worker")
    w.push_token, w.push_provider = body.push_token, body.provider
    db.commit()
    return {"ok": True, "note": "Stored. FCM sending is not wired yet; app should poll /alerts."}


def task_out(t: Task) -> dict:
    return {"id": t.id, "manhole_id": t.manhole_id, "worker_id": t.worker_id, "type": t.type,
            "title_key": t.title_key, "status": t.status, "due_at": iso(t.due_at), "assigned_by": t.assigned_by,
            "note": t.note}


@api.get("/tasks")
def list_tasks(worker_id: str | None = None, db: Session = Depends(get_db)):
    q = select(Task).order_by(Task.created_at.desc())
    if worker_id:
        q = q.where(Task.worker_id == worker_id)
    return [task_out(t) for t in db.scalars(q).all()]


class TaskIn(BaseModel):
    manhole_id: str
    worker_id: str
    type: Literal["cleaning", "device_maintenance", "inspection"]
    title_key: str | None = None
    due_at: datetime | None = None
    assigned_by: str = "supervisor"
    note: str = ""


@api.post("/tasks")
def create_task(body: TaskIn, db: Session = Depends(get_db)):
    get_mh(db, body.manhole_id)
    if not db.get(Worker, body.worker_id):
        raise HTTPException(404, "unknown worker")
    n = (db.query(Task).count() or 0) + 1
    t = Task(id=f"TK-{n:04d}", manhole_id=body.manhole_id, worker_id=body.worker_id, type=body.type,
             title_key=body.title_key or f"task.{body.type}", due_at=to_naive_utc(body.due_at),
             assigned_by=body.assigned_by, note=body.note)
    db.add(t)
    audit(db, body.assigned_by, "task_created", t.id, worker_id=body.worker_id, manhole_id=body.manhole_id)
    db.commit()
    return task_out(t)


def _task_status(db: Session, task_id: str, status: str) -> dict:
    t = db.get(Task, task_id)
    if not t:
        raise HTTPException(404, "unknown task")
    t.status = status
    if status == "done":
        t.done_at = utcnow()
    audit(db, t.worker_id, f"task_{status}", task_id)
    db.commit()
    return task_out(t)


@api.post("/tasks/{task_id}/accept")
def accept_task(task_id: str, db: Session = Depends(get_db)):
    return _task_status(db, task_id, "accepted")


@api.post("/tasks/{task_id}/done")
def done_task(task_id: str, db: Session = Depends(get_db)):
    return _task_status(db, task_id, "done")


class CheckinIn(BaseModel):
    worker_id: str
    manhole_id: str
    task_id: str | None = None
    ts: datetime | None = None
    lat: float | None = None
    lon: float | None = None


@api.post("/checkins")
def checkin(body: CheckinIn, db: Session = Depends(get_db)):
    get_mh(db, body.manhole_id)
    c = Checkin(worker_id=body.worker_id, manhole_id=body.manhole_id, task_id=body.task_id,
                ts=to_naive_utc(body.ts) or utcnow(), lat=body.lat, lon=body.lon)
    db.add(c)
    if body.task_id and (t := db.get(Task, body.task_id)) and t.status in ("assigned", "accepted"):
        t.status = "checked_in"
    audit(db, body.worker_id, "checkin", body.manhole_id, task_id=body.task_id)
    db.commit()
    open_alerts = db.scalars(select(Alert).where(Alert.manhole_id == body.manhole_id, Alert.status != "closed")).all()
    return {"ok": True, "open_alerts": [alert_out(a) for a in open_alerts],
            "note": "Arrival recorded. This is not permission to enter.", "safety": SAFETY_FOOTER}


class EmergencyIn(BaseModel):
    worker_id: str
    manhole_id: str | None = None
    ts: datetime | None = None
    lat: float | None = None
    lon: float | None = None


@api.post("/emergency")
def emergency(body: EmergencyIn, db: Session = Depends(get_db)):
    w = db.get(Worker, body.worker_id)
    if not w:
        raise HTTPException(404, "unknown worker")
    e = Emergency(worker_id=w.id, manhole_id=body.manhole_id, ts=to_naive_utc(body.ts) or utcnow(),
                  lat=body.lat, lon=body.lon)
    db.add(e)
    where = body.manhole_id or (f"{body.lat},{body.lon}" if body.lat is not None else "unknown location")
    d = send_sms(db, w.supervisor_phone, f"SafeSewer EMERGENCY: {w.name} needs help at {where}. Call now.")
    audit(db, w.id, "emergency", body.manhole_id or "", lat=body.lat, lon=body.lon)
    db.commit()
    return {"ok": True, "emergency_id": e.id, "sms_status": d.status}


@api.get("/emergencies")
def list_emergencies(db: Session = Depends(get_db)):
    return [{"id": e.id, "worker_id": e.worker_id, "manhole_id": e.manhole_id, "ts": iso(e.ts), "lat": e.lat,
             "lon": e.lon, "status": e.status}
            for e in db.scalars(select(Emergency).order_by(Emergency.id.desc()).limit(50)).all()]


# ---------- network, methane, compare, suggestions ----------
@api.get("/network/first-change")
def first_change(window_min: int = 60, db: Session = Depends(get_db)):
    return analytics.first_change(db, window_min)


@api.get("/methane/hotspots")
def hotspots(hours: int = 24, db: Session = Depends(get_db)):
    return analytics.methane_hotspots(db, hours)


@api.get("/methane/events")
def methane_events(db: Session = Depends(get_db)):
    rows = db.scalars(select(MethaneEvent).order_by(MethaneEvent.id.desc()).limit(200)).all()
    return {"note": "Raw MQ-4 trend events, not methane concentration.",
            "events": [{"id": e.id, "manhole_id": e.manhole_id, "started_at": iso(e.started_at),
                        "ended_at": iso(e.ended_at), "peak_mq4_raw": e.peak_mq4_raw,
                        "baseline_mq4_raw": e.baseline_mq4_raw, "simulated": e.simulated} for e in rows]}


@api.get("/compare")
def compare(manhole_id: str, at: datetime | None = None, window_h: float = 2, db: Session = Depends(get_db)):
    """Before/after around a time, e.g. a cleaning. Default 'at' = last finished task for that manhole."""
    get_mh(db, manhole_id)
    at_ = to_naive_utc(at)
    if at_ is None:
        t = db.scalar(select(Task).where(Task.manhole_id == manhole_id, Task.done_at.is_not(None))
                      .order_by(Task.done_at.desc()).limit(1))
        if not t:
            raise HTTPException(400, "give ?at= or finish a task for this manhole first")
        at_ = t.done_at
    return analytics.compare(db, manhole_id, at_, window_h)


@api.get("/suggestions")
def suggestions(manhole_id: str, db: Session = Depends(get_db)):
    get_mh(db, manhole_id)
    return analytics.suggestions(db, manhole_id)


# ---------- devices, audit, exports ----------
@api.get("/devices")
def devices(db: Session = Depends(get_db)):
    now = utcnow()
    out = []
    for d in db.scalars(select(Device).order_by(Device.id)).all():
        age = (now - d.last_seen).total_seconds() if d.last_seen else None
        out.append({"id": d.id, "manhole_id": d.manhole_id, "simulated": d.simulated, "fw": d.fw,
                    "last_seen": iso(d.last_seen), "online": age is not None and age <= settings.offline_after_s,
                    "battery_v": d.battery_v, "rssi_dbm": d.rssi_dbm, "uptime_s": d.uptime_s,
                    "missed_readings": d.missed_readings})
    return out


@api.get("/audit")
def audit_list(limit: int = 200, db: Session = Depends(get_db)):
    return [{"ts": iso(a.ts), "actor": a.actor, "action": a.action, "target": a.target, "detail": a.detail}
            for a in db.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(limit)).all()]


@api.get("/deliveries")
def deliveries(limit: int = 100, db: Session = Depends(get_db)):
    return [{"ts": iso(d.created_at), "channel": d.channel, "to": d.to, "body": d.body, "status": d.status,
             "error": d.error}
            for d in db.scalars(select(AlertDelivery).order_by(AlertDelivery.id.desc()).limit(limit)).all()]


@api.get("/export.csv")
def export_csv(manhole_id: str | None = None, hours: int = 24, db: Session = Depends(get_db)):
    q = select(Reading).where(Reading.ts >= utcnow() - timedelta(hours=hours)).order_by(Reading.ts)
    if manhole_id:
        q = q.where(Reading.manhole_id == manhole_id)
    buf = io.StringIO()
    w = csv.writer(buf)
    w.writerow(["ts_utc", "manhole_id", "device_id", "simulated", "mq136_raw", "mq7_raw", "mq4_raw", "gas_warm",
                "water_level_cm", "temp_c", "rh_pct", "battery_v", "rssi_dbm"])
    for r in db.scalars(q).all():
        w.writerow([iso(r.ts), r.manhole_id, r.device_id, r.simulated, r.mq136, r.mq7, r.mq4, r.gas_warm,
                    r.water_level_cm, r.temp_c, r.rh_pct, r.battery_v, r.rssi_dbm])
    audit(db, "dashboard", "export_csv", manhole_id or "all", hours=hours)
    db.commit()
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": "attachment; filename=safesewer_readings.csv"})


@api.get("/report.pdf")
def report_pdf(db: Session = Depends(get_db)):
    from .report import build_pdf
    pdf = build_pdf(db, [manhole_out(db, m) for m in db.scalars(select(Manhole).order_by(Manhole.id)).all()])
    audit(db, "dashboard", "export_pdf")
    db.commit()
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": "attachment; filename=safesewer_report.pdf"})


# ---------- simulator control ----------
class ScenarioIn(BaseModel):
    scenario: Literal["normal", "blockage", "gas_rise", "rain_surge"]
    manhole_id: str | None = None


@api.post("/sim/scenario")
def set_scenario(body: ScenarioIn, db: Session = Depends(get_db)):
    if not settings.sim_enabled:
        raise HTTPException(400, "simulator is off (SIM_ENABLED=false)")
    sim.set_scenario(body.scenario, body.manhole_id)
    audit(db, "demo", "sim_scenario", body.manhole_id or "", scenario=body.scenario)
    db.commit()
    return {"ok": True, "scenario": body.scenario, "manhole_id": sim.target, "simulated": True}


@api.get("/sim/status")
def sim_status():
    return {"enabled": settings.sim_enabled, "scenario": sim.scenario, "target": sim.target,
            "tick": sim.tick_in_scenario, "nodes": list(sim.nodes)}


@app.get("/health")
def health():
    return {"ok": True}


app.include_router(api)
