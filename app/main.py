import asyncio
import hmac
import csv
import io
import logging
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Literal

from fastapi import APIRouter, Body, Depends, FastAPI, Header, HTTPException, Query, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field
from sqlalchemy import select
from sqlalchemy.orm import Session

from . import analytics, rules, visits
from .analytics import iso
from .config import SAFETY_FOOTER, settings
from .db import Base, SessionLocal, engine, get_db
from .ingest import IngestError, ReadingIn, ingest
from .models import (StaffUser, Alert, AlertDelivery, AuditLog, Checkin, Device, Emergency, Manhole, MethaneEvent, Reading,
                     Score, SiteVisit, Task, VisitLocation, Worker, utcnow)
from .notify import DEFAULT_DEVICE_KEYS, is_blocked, send_sms, supervisor_phones
from .seed import seed

logging.basicConfig(level=logging.INFO)


async def scores_loop():
    from .scoring import score_all
    while True:
        with SessionLocal() as db:
            await asyncio.to_thread(score_all, db)
        await asyncio.sleep(settings.scores_every_s)


async def offline_watch():
    while True:
        await asyncio.sleep(30)
        with SessionLocal() as db:
            rules.check_offline(db)
            visits.check_overdue(db)


def _add_missing_columns():
    """Tiny migration for databases created before a column existed."""
    from sqlalchemy import inspect, text
    wanted = {
        "workers": [("pin_hash", "VARCHAR(200)"), ("active", "BOOLEAN"), ("source", "VARCHAR(20)"),
                    ("created_at", "TIMESTAMP")],
        "sensor_readings": [("relayed_by", "VARCHAR(20)"), ("lora_rssi_dbm", "INTEGER"), ("lora_snr_db", "FLOAT"),
                            ("health", "JSON")],
        "devices": [("health", "JSON"), ("health_at", "TIMESTAMP")],
        "site_visits": [("last_lat", "FLOAT"), ("last_lon", "FLOAT"), ("last_accuracy_m", "FLOAT"),
                        ("last_location_at", "TIMESTAMP")],
    }
    insp = inspect(engine)
    for table, cols in wanted.items():
        have = {c["name"] for c in insp.get_columns(table)}
        for name, typ in cols:
            if name not in have:
                with engine.begin() as conn:
                    conn.execute(text(f"ALTER TABLE {table} ADD COLUMN {name} {typ}"))
    with SessionLocal() as db:
        _ensure_admin(db)
        BLOCKED_WORKERS.clear()
        BLOCKED_WORKERS.update(db.scalars(select(Worker.id).where(Worker.active.is_(False))).all())
        w = db.get(Worker, "W-001")
        if w and not w.pin_hash:
            from .auth import hash_pin
            w.phone, w.pin_hash = "+919876543210", hash_pin("1234")
            db.commit()


def _ensure_admin(db: Session) -> None:
    """Create the first admin from ADMIN_USERNAME / ADMIN_PASSWORD (or a random password, printed once)."""
    import secrets as _s

    from .auth import check_password, hash_password
    if db.scalar(select(StaffUser).limit(1)) is not None:
        u = db.scalar(select(StaffUser).where(StaffUser.username == settings.admin_username.lower()))
        if u and settings.admin_password and not check_password(settings.admin_password, u.password_hash):
            u.password_hash = hash_password(settings.admin_password)  # env password changed
            db.commit()
        return
    pw = settings.admin_password or _s.token_urlsafe(9)
    db.add(StaffUser(id="U-001", username=settings.admin_username.lower(), name="Admin", role="admin",
                     password_hash=hash_password(pw)))
    db.commit()
    if not settings.admin_password:
        logging.getLogger("safesewer.auth").warning(
            "Created admin '%s' with random password: %s  (set ADMIN_PASSWORD to choose your own)",
            settings.admin_username, pw)


@asynccontextmanager
async def lifespan(app: FastAPI):
    Base.metadata.create_all(engine)
    _add_missing_columns()
    with SessionLocal() as db:
        seed(db)
        if settings.purge_simulated_on_start:
            from .cleanup import real_data_only
            real_data_only(db)
    for k, bad in (("device_keys_default", True), ("supervisor_phone_set", False), ("app_secret_set", False)):
        if security_status()[k] is bad:
            logging.getLogger("safesewer").warning("SECURITY: %s=%s - set it in the Render environment", k, bad)
    tasks = [asyncio.create_task(offline_watch())]
    if settings.scores_every_s > 0:
        tasks.append(asyncio.create_task(scores_loop()))
    yield
    for t in tasks:
        t.cancel()


app = FastAPI(title="SafeSewer API", version="0.2.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=["*"], allow_methods=["*"], allow_headers=["*"])
api = APIRouter(prefix="/api/v1")


# ---------------- auth ----------------
class Principal(BaseModel):
    id: str
    role: str  # admin / supervisor / worker / service

    @property
    def is_staff(self) -> bool:
        return self.role in ("admin", "supervisor", "service")


BLOCKED_WORKERS: set[str] = set()  # loaded at startup, updated on PATCH /workers


class RateLimit:
    """Small in-memory sliding-window limiter (one Render instance)."""
    def __init__(self, max_hits: int, window_s: int):
        self.max, self.window, self.hits = max_hits, window_s, {}

    def _recent(self, key: str) -> list[float]:
        import time
        now = time.time()
        lst = [t for t in self.hits.get(key, []) if now - t < self.window]
        self.hits[key] = lst
        return lst

    def blocked(self, key: str) -> bool:
        return len(self._recent(key)) >= self.max

    def hit(self, key: str) -> None:
        import time
        self._recent(key).append(time.time())

    def clear(self, key: str) -> None:
        self.hits.pop(key, None)


SIGNUP_LIMIT = RateLimit(5, 3600)       # sign-ups per IP per hour
LOGIN_FAIL_LIMIT = RateLimit(10, 900)   # failed logins per phone per 15 min
ADMIN_FAIL_LIMIT = RateLimit(10, 900)   # failed staff logins per username and per IP per 15 min


def client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for", "")
    return fwd.split(",")[0].strip() or (request.client.host if request.client else "?")


def current(authorization: str | None = Header(None)) -> Principal:
    """401 if no/invalid token. 403 for a worker blocked by an admin."""
    from .auth import read_role_token
    tok = (authorization or "").removeprefix("Bearer ").strip()
    got = read_role_token(tok) if tok else None
    if not got:
        raise HTTPException(401, "login required", headers={"WWW-Authenticate": "Bearer"})
    if got[1] == "worker" and got[0] in BLOCKED_WORKERS:
        raise HTTPException(403, "this account is blocked; ask your supervisor")
    return Principal(id=got[0], role=got[1])


def staff(p: Principal = Depends(current)) -> Principal:
    """403 unless admin/supervisor."""
    if p.role not in ("admin", "supervisor"):
        raise HTTPException(403, "admin or supervisor only")
    return p


def staff_or_service(authorization: str | None = Header(None),
                     x_service_key: str | None = Header(None)) -> Principal:
    """For the DRP/SHI module: staff token, or X-Service-Key when SERVICE_KEY is set."""
    if settings.service_key and x_service_key and hmac.compare_digest(x_service_key, settings.service_key):
        return Principal(id="drp_shi_module", role="service")
    return staff(current(authorization))


def assigned_manholes(db: Session, worker_id: str) -> set[str]:
    return set(db.scalars(select(Task.manhole_id).where(Task.worker_id == worker_id, Task.status != "done")).all())


def audit(db: Session, actor: str, action: str, target: str = "", **detail):
    db.add(AuditLog(actor=actor, action=action, target=target, detail=detail))


def to_naive_utc(dt: datetime | None) -> datetime | None:
    if dt is None:
        return None
    return dt.astimezone(timezone.utc).replace(tzinfo=None) if dt.tzinfo else dt


# ---------- serializers ----------
def alert_out(a: Alert) -> dict:
    return {"id": f"AL-{a.pk:06d}", "manhole_id": a.manhole_id, "type": a.type, "level": a.level,
            "message_key": f"alert.{a.type}.{a.level}", "detail": a.detail, "sensor": a.sensor,
            "simulated": a.simulated, "created_at": iso(a.created_at), "status": a.status,
            "acknowledged_by": a.acknowledged_by, "condition_cleared_at": iso(a.closed_at),
            "safety": SAFETY_FOOTER}


def reading_out(r: Reading | None) -> dict | None:
    if not r:
        return None
    return {"ts": iso(r.ts), "device_id": r.device_id, "simulated": r.simulated, "seq": r.seq,
            "gas_raw": {"mq136": r.mq136, "mq7": r.mq7, "mq4": r.mq4}, "gas_warm": r.gas_warm,
            "water_distance_cm": r.water_distance_cm, "water_level_cm": r.water_level_cm,
            "temp_c": r.temp_c, "rh_pct": r.rh_pct, "battery_v": r.battery_v, "rssi_dbm": r.rssi_dbm,
            "relayed_by": r.relayed_by, "lora_rssi_dbm": r.lora_rssi_dbm, "lora_snr_db": r.lora_snr_db,
            "health": r.health}


def latest_score(db: Session, mh_id: str) -> dict | None:
    s = db.scalar(select(Score).where(Score.manhole_id == mh_id).order_by(Score.id.desc()).limit(1))
    return s.payload if s else None


def _score(scores: dict | None, key: str) -> float | None:
    part = (scores or {}).get(key)
    return part.get("score") if isinstance(part, dict) else None


def manhole_out(db: Session, mh: Manhole, for_worker: bool = False) -> dict:
    last = db.scalar(select(Reading).where(Reading.manhole_id == mh.id).order_by(Reading.ts.desc()).limit(1))
    open_alerts = db.scalars(select(Alert).where(Alert.manhole_id == mh.id, Alert.status != "closed")).all()
    dev = db.scalar(select(Device).where(Device.manhole_id == mh.id))
    # "no_alert" on purpose: the system never calls a manhole "safe"
    status = "no_alert"
    if dev is None or dev.last_seen is None or (utcnow() - dev.last_seen).total_seconds() > settings.offline_after_s:
        status = "offline"
    if any(a.level == "danger" for a in open_alerts):
        status = "danger"
    elif any(a.level == "warning" for a in open_alerts) and status != "offline":
        status = "warning"
    scores = None if for_worker else latest_score(db, mh.id)
    upstream = db.scalars(select(Manhole.id).where(Manhole.downstream_id == mh.id)).all()
    return {"id": mh.id, "name": mh.name, "area": mh.area, "lat": mh.lat, "lon": mh.lon, "depth_cm": mh.depth_cm,
            "upstream": list(upstream), "downstream": [mh.downstream_id] if mh.downstream_id else [],
            "device_id": dev.id if dev else None, "simulated": bool(dev and dev.simulated), "status": status,
            "device_health": dev.health if dev else None,
            "open_alerts": len(open_alerts), "last_seen": iso(dev.last_seen) if dev else None,
            "latest": reading_out(last),
            "shi_score": _score(scores, "shi"), "drp_score": _score(scores, "drp"),
            "scores": scores}


def get_mh(db: Session, mh_id: str) -> Manhole:
    mh = db.get(Manhole, mh_id)
    if not mh:
        raise HTTPException(404, f"unknown manhole {mh_id}")
    return mh


# ---------- readings ----------
def _key_ok(device_id: str | None, given: str | None) -> bool:
    key = settings.device_key_map().get(device_id or "")
    return bool(key and given and hmac.compare_digest(key.encode(), given.encode()))


def _check_device_key(p: ReadingIn, x_device_key: str | None) -> None:
    """The device's own key, or (for LoRa relaying) the key of the gateway named in relayed_by.
    A device with no configured key is always rejected (the simulator does not use this endpoint)."""
    if _key_ok(p.device_id, x_device_key):
        return
    if p.relayed_by and p.relayed_by != p.device_id and _key_ok(p.relayed_by, x_device_key) \
            and p.device_id in settings.device_key_map():
        return
    raise HTTPException(401, "bad device key")


@api.post("/readings")
def post_reading(p: ReadingIn, db: Session = Depends(get_db), x_device_key: str | None = Header(None)):
    _check_device_key(p, x_device_key)
    try:
        r, new = ingest(db, p)
    except IngestError as e:
        raise HTTPException(e.status, e.msg)
    open_alerts = [] if r is None else db.scalars(
        select(Alert).where(Alert.manhole_id == r.manhole_id, Alert.status == "open")).all()
    return {"ok": True, "duplicate": r is None, "alerts": [alert_out(a) for a in open_alerts]}


class BatchIn(BaseModel):
    readings: list[ReadingIn]


@api.post("/readings/batch")
def post_readings_batch(body: BatchIn, db: Session = Depends(get_db), x_device_key: str | None = Header(None)):
    """NODE_2 uploads its own reading and NODE_1's relayed LoRa reading in one HTTPS call.
    Each item is checked like POST /readings; one bad item does not block the others."""
    if not 1 <= len(body.readings) <= 20:
        raise HTTPException(422, "send 1 to 20 readings")
    results = []
    for p in body.readings:
        try:
            _check_device_key(p, x_device_key)
            r, _ = ingest(db, p)
            open_alerts = [] if r is None else db.scalars(
                select(Alert).where(Alert.manhole_id == r.manhole_id, Alert.status == "open")).all()
            results.append({"device_id": p.device_id, "seq": p.seq, "ok": True, "duplicate": r is None,
                            "alerts": [alert_out(a) for a in open_alerts]})
        except HTTPException as e:
            db.rollback()
            results.append({"device_id": p.device_id, "seq": p.seq, "ok": False, "error": e.detail})
        except IngestError as e:
            db.rollback()
            results.append({"device_id": p.device_id, "seq": p.seq, "ok": False, "error": e.msg})
    return {"ok": all(x["ok"] for x in results), "results": results}


# ---------- manholes ----------
@api.get("/manholes")
def list_manholes(db: Session = Depends(get_db), user: Principal = Depends(current)):
    # Workers see every manhole's alert status (safety info), but never SHI/DRP scores.
    return [manhole_out(db, m, for_worker=not user.is_staff) for m in db.scalars(select(Manhole).order_by(Manhole.id)).all()]


@api.get("/manholes/{mh_id}")
def get_manhole(mh_id: str, db: Session = Depends(get_db), user: Principal = Depends(current)):
    return manhole_out(db, get_mh(db, mh_id), for_worker=not user.is_staff)


class ManholePatch(BaseModel):
    name: str | None = None
    area: str | None = None
    depth_cm: float | None = None
    lat: float | None = None
    lon: float | None = None
    downstream_id: str | None = None


@api.patch("/manholes/{mh_id}")
def patch_manhole(mh_id: str, body: ManholePatch, db: Session = Depends(get_db), user: Principal = Depends(staff)):
    """Set real details measured on site (depth, name, location). Only fields sent are changed."""
    mh = get_mh(db, mh_id)
    changes = body.model_dump(exclude_unset=True)
    if "depth_cm" in changes and not (20 <= (changes["depth_cm"] or 0) <= 2000):
        raise HTTPException(422, "depth_cm must be between 20 and 2000")
    if changes.get("downstream_id"):
        get_mh(db, changes["downstream_id"])
    for k, v in changes.items():
        setattr(mh, k, v)
    audit(db, user.id, "manhole_updated", mh_id, **{k: v for k, v in changes.items()})
    db.commit()
    return manhole_out(db, mh)


@api.get("/manholes/{mh_id}/readings")
def manhole_readings(mh_id: str, start: datetime | None = Query(None, alias="from"),
                     end: datetime | None = Query(None, alias="to"), limit: int = 2000,
                     db: Session = Depends(get_db), user: Principal = Depends(staff)):
    get_mh(db, mh_id)
    end_ = to_naive_utc(end) or utcnow()
    start_ = to_naive_utc(start) or end_ - timedelta(hours=1)
    rows = db.scalars(select(Reading).where(Reading.manhole_id == mh_id, Reading.ts >= start_, Reading.ts <= end_)
                      .order_by(Reading.ts.desc()).limit(min(limit, 50000))).all()
    return {"manhole_id": mh_id, "simulated": any(r.simulated for r in rows),
            "readings": [reading_out(r) for r in reversed(rows)]}


@api.get("/manholes/{mh_id}/water-level")
def water_level(mh_id: str, start: datetime | None = Query(None, alias="from"),
                end: datetime | None = Query(None, alias="to"), db: Session = Depends(get_db), user: Principal = Depends(staff_or_service)):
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
def post_scores(mh_id: str, payload: dict = Body(...), db: Session = Depends(get_db), user: Principal = Depends(staff_or_service)):
    get_mh(db, mh_id)
    db.add(Score(manhole_id=mh_id, payload=payload))
    audit(db, user.id, "scores_posted", mh_id)
    db.commit()
    return {"ok": True}


@api.get("/manholes/{mh_id}/scores")
def get_scores(mh_id: str, db: Session = Depends(get_db), user: Principal = Depends(staff)):
    get_mh(db, mh_id)
    s = latest_score(db, mh_id)
    if s is None:
        raise HTTPException(404, "no scores yet")
    return s


# ---------- alerts ----------
@api.get("/alerts")
def list_alerts(status: str | None = None, manhole_id: str | None = None, limit: int = 200,
                db: Session = Depends(get_db), user: Principal = Depends(current)):
    q = select(Alert).order_by(Alert.pk.desc()).limit(limit)
    if status == "open":
        q = q.where(Alert.status != "closed")  # open + acknowledged but not cleared
    elif status:
        q = q.where(Alert.status == status)
    if manhole_id:
        q = q.where(Alert.manhole_id == manhole_id)
    return [alert_out(a) for a in db.scalars(q).all()]


class AckIn(BaseModel):
    by: str | None = None  # ignored: the audit log uses the logged-in user


def parse_alert_id(alert_id: str) -> int:
    try:
        return int(alert_id.removeprefix("AL-"))
    except ValueError:
        raise HTTPException(404, "bad alert id")


@api.post("/alerts/{alert_id}/ack")
def ack_alert(alert_id: str, body: AckIn, db: Session = Depends(get_db), user: Principal = Depends(current)):
    a = db.get(Alert, parse_alert_id(alert_id))
    if not a:
        raise HTTPException(404, "unknown alert")
    if user.role == "worker":
        mine = assigned_manholes(db, user.id) | {v.manhole_id for v in [_open_visit(db, user.id)] if v}
        if a.manhole_id not in mine:
            raise HTTPException(403, "you can only acknowledge alerts for your assigned manholes")
        if a.type == "worker_overdue":
            raise HTTPException(403, "a supervisor must acknowledge this alert")
    if a.status == "open":
        a.status, a.acknowledged_by, a.acknowledged_at = "acknowledged", user.id, utcnow()
    audit(db, user.id, "alert_ack", alert_id, role=user.role)
    db.commit()
    return alert_out(a)


# ---------- workers, tasks, check-ins, emergency ----------
def worker_out(w: Worker) -> dict:
    own = (w.supervisor_phone or "").strip()
    return {"id": w.id, "name": w.name, "phone": w.phone, "lang": w.lang,
            "supervisor_phone": own if own and not is_blocked(own) else settings.supervisor_phone,
            "active": w.active is not False, "source": w.source or "admin", "created_at": iso(w.created_at)}


class LoginIn(BaseModel):
    phone: str
    pin: str


@api.post("/auth/login")
def login(body: LoginIn, db: Session = Depends(get_db)):
    from .auth import check_pin, make_token, normalize_phone
    phone = normalize_phone(body.phone)
    if LOGIN_FAIL_LIMIT.blocked(phone):
        raise HTTPException(429, "too many wrong tries; wait 15 minutes")
    w = next((w for w in db.scalars(select(Worker)).all() if normalize_phone(w.phone) == phone), None)
    if not w or not check_pin(body.pin, w.pin_hash):
        LOGIN_FAIL_LIMIT.hit(phone)
        raise HTTPException(401, "wrong phone or PIN")
    if w.active is False:
        raise HTTPException(403, "this account is blocked; ask your supervisor")
    LOGIN_FAIL_LIMIT.clear(phone)
    audit(db, w.id, "login", role="worker")
    db.commit()
    return {"token": make_token(w.id), "worker": worker_out(w)}


class SignupIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    phone: str = Field(min_length=10, max_length=20)
    pin: str = Field(pattern=r"^\d{4,6}$")
    lang: Literal["mr", "hi", "en"] = "mr"
    supervisor_phone: str | None = None


def _next_worker_id(db: Session) -> str:
    n = 1
    while db.get(Worker, f"W-{n:03d}"):
        n += 1
    return f"W-{n:03d}"


@api.post("/auth/signup")
def signup(body: SignupIn, request: Request, db: Session = Depends(get_db)):
    """Cleaner creates their own account in the app (no token). Admin can block it later."""
    from .auth import hash_pin, make_token, normalize_phone
    ip = client_ip(request)
    if SIGNUP_LIMIT.blocked(ip):
        raise HTTPException(429, "too many sign-ups from this network; try again later")
    if len(normalize_phone(body.phone)) != 10:
        raise HTTPException(422, "enter a 10-digit mobile number")
    if _phone_taken(db, body.phone):
        raise HTTPException(409, "this phone number is already registered; log in instead")
    SIGNUP_LIMIT.hit(ip)
    w = Worker(id=_next_worker_id(db), name=body.name.strip(), phone=body.phone.strip(), lang=body.lang,
               supervisor_phone=(body.supervisor_phone or "").strip(),
               pin_hash=hash_pin(body.pin), active=True, source="self_signup", created_at=utcnow())
    db.add(w)
    audit(db, w.id, "worker_signup", w.id, role="worker")
    send_sms(db, settings.supervisor_phone,
             f"SAFESEWER: NEW CLEANER SIGNED UP - {w.name.upper()} ({w.id}, {w.phone}). BLOCK IN DASHBOARD IF UNKNOWN.")
    db.commit()
    return {"token": make_token(w.id), "worker": worker_out(w)}


class AdminLoginIn(BaseModel):
    username: str
    password: str


def staff_out(u: StaffUser) -> dict:
    return {"id": u.id, "name": u.name, "username": u.username, "role": u.role}


@api.post("/auth/admin/login")
def admin_login(body: AdminLoginIn, request: Request, db: Session = Depends(get_db)):
    from .auth import check_password, make_role_token
    name = body.username.strip().lower()
    keys = (f"user:{name}", f"ip:{client_ip(request)}")
    if any(ADMIN_FAIL_LIMIT.blocked(k) for k in keys):
        raise HTTPException(429, "too many wrong tries; wait 15 minutes")
    u = db.scalar(select(StaffUser).where(StaffUser.username == name))
    if not u or not check_password(body.password, u.password_hash):
        for k in keys:
            ADMIN_FAIL_LIMIT.hit(k)
        raise HTTPException(401, "wrong username or password")
    ADMIN_FAIL_LIMIT.clear(keys[0])
    audit(db, u.id, "login", role=u.role)
    db.commit()
    return {"token": make_role_token(u.id, u.role), "user": staff_out(u)}


@api.get("/auth/me")
def me(user: Principal = Depends(current), db: Session = Depends(get_db)):
    """Worker token -> worker object (as before). Staff token -> {user}."""
    if user.role == "worker":
        w = db.get(Worker, user.id)
        if not w:
            raise HTTPException(401, "not logged in")
        return worker_out(w)
    u = db.get(StaffUser, user.id)
    if not u:
        raise HTTPException(401, "not logged in")
    return {"user": staff_out(u)}


@api.get("/workers")
def list_workers(db: Session = Depends(get_db), user: Principal = Depends(staff)):
    return [worker_out(w) for w in db.scalars(select(Worker).order_by(Worker.id)).all()]


@api.get("/workers/{worker_id}")
def get_worker(worker_id: str, db: Session = Depends(get_db), user: Principal = Depends(current)):
    if not user.is_staff and user.id != worker_id:
        raise HTTPException(403, "workers can only see themselves")
    w = db.get(Worker, worker_id)
    if not w:
        raise HTTPException(404, "unknown worker")
    return worker_out(w)


class WorkerIn(BaseModel):
    id: str | None = Field(default=None, pattern=r"^W-\d{3,5}$")
    name: str = Field(min_length=1, max_length=100)
    phone: str = Field(min_length=10, max_length=20)
    pin: str = Field(pattern=r"^\d{4,6}$")
    lang: Literal["mr", "hi", "en"] = "mr"
    supervisor_phone: str | None = None


class WorkerPatch(BaseModel):
    name: str | None = Field(default=None, min_length=1, max_length=100)
    phone: str | None = Field(default=None, min_length=10, max_length=20)
    pin: str | None = Field(default=None, pattern=r"^\d{4,6}$")
    lang: Literal["mr", "hi", "en"] | None = None
    supervisor_phone: str | None = None
    active: bool | None = None


def _phone_taken(db: Session, phone: str, except_id: str | None = None) -> bool:
    from .auth import normalize_phone
    n = normalize_phone(phone)
    return any(normalize_phone(w.phone) == n and w.id != except_id for w in db.scalars(select(Worker)).all())


@api.post("/workers")
def create_worker(body: WorkerIn, db: Session = Depends(get_db), user: Principal = Depends(staff)):
    from .auth import hash_pin
    wid = body.id or _next_worker_id(db)
    if db.get(Worker, wid):
        raise HTTPException(409, "worker id already exists")
    if _phone_taken(db, body.phone):
        raise HTTPException(409, "another worker has this phone number")
    w = Worker(id=wid, name=body.name.strip(), phone=body.phone.strip(), lang=body.lang,
               supervisor_phone=(body.supervisor_phone or "").strip(), pin_hash=hash_pin(body.pin),
               active=True, source="admin", created_at=utcnow())
    db.add(w)
    audit(db, user.id, "worker_created", wid)
    db.commit()
    return worker_out(w)


@api.patch("/workers/{worker_id}")
def patch_worker(worker_id: str, body: WorkerPatch, db: Session = Depends(get_db), user: Principal = Depends(staff)):
    from .auth import hash_pin
    w = db.get(Worker, worker_id)
    if not w:
        raise HTTPException(404, "unknown worker")
    if body.phone and _phone_taken(db, body.phone, except_id=w.id):
        raise HTTPException(409, "another worker has this phone number")
    changed = []
    for f in ("name", "phone", "lang", "supervisor_phone"):
        val = getattr(body, f)
        if val is not None:
            setattr(w, f, val.strip() if isinstance(val, str) else val)
            changed.append(f)
    if body.pin:
        w.pin_hash = hash_pin(body.pin)
        changed.append("pin")
    if body.active is not None:
        w.active = body.active
        (BLOCKED_WORKERS.discard if body.active else BLOCKED_WORKERS.add)(w.id)
        changed.append("active")
    audit(db, user.id, "worker_updated", w.id, fields=changed)  # never the PIN itself
    db.commit()
    return worker_out(w)


@api.post("/workers/{worker_id}/test-sms")
def worker_test_sms(worker_id: str, db: Session = Depends(get_db), user: Principal = Depends(staff)):
    w = db.get(Worker, worker_id)
    if not w:
        raise HTTPException(404, "unknown worker")
    d = send_sms(db, w.phone, f"SAFESEWER TEST: this number will get danger alerts for {w.name}.")
    audit(db, user.id, "worker_test_sms", w.id)
    db.commit()
    return {"id": d.id, "to": d.to, "status": d.status, "body": d.body}


class PushIn(BaseModel):
    push_token: str
    provider: Literal["fcm"] = "fcm"


@api.post("/workers/{worker_id}/push-token")
def push_token(worker_id: str, body: PushIn, db: Session = Depends(get_db), user: Principal = Depends(current)):
    if user.id != worker_id and not user.is_staff:
        raise HTTPException(403, "workers can only set their own push token")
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
def list_tasks(worker_id: str | None = None, manhole_id: str | None = None, db: Session = Depends(get_db), user: Principal = Depends(current)):
    q = select(Task).order_by(Task.created_at.desc())
    if not user.is_staff:
        worker_id = user.id  # workers only ever see their own tasks
    if worker_id:
        q = q.where(Task.worker_id == worker_id)
    if manhole_id:
        q = q.where(Task.manhole_id == manhole_id)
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
def create_task(body: TaskIn, db: Session = Depends(get_db), user: Principal = Depends(staff)):
    get_mh(db, body.manhole_id)
    if not db.get(Worker, body.worker_id):
        raise HTTPException(404, "unknown worker")
    last = db.scalar(select(Task.id).order_by(Task.id.desc()).limit(1))
    n = int(last.split("-")[1]) + 1 if last else 1
    t = Task(id=f"TK-{n:04d}", manhole_id=body.manhole_id, worker_id=body.worker_id, type=body.type,
             title_key=body.title_key or f"task.{body.type}", due_at=to_naive_utc(body.due_at),
             assigned_by=body.assigned_by, note=body.note)
    db.add(t)
    t.assigned_by = user.id
    audit(db, user.id, "task_created", t.id, worker_id=body.worker_id, manhole_id=body.manhole_id)
    db.commit()
    return task_out(t)


def _task_status(db: Session, task_id: str, status: str, user: Principal) -> dict:
    t = db.get(Task, task_id)
    if not t:
        raise HTTPException(404, "unknown task")
    if not user.is_staff and t.worker_id != user.id:
        raise HTTPException(403, "not your task")
    t.status = status
    if status == "done":
        t.done_at = utcnow()
    audit(db, user.id, f"task_{status}", task_id)
    db.commit()
    return task_out(t)


@api.post("/tasks/{task_id}/accept")
def accept_task(task_id: str, db: Session = Depends(get_db), user: Principal = Depends(current)):
    return _task_status(db, task_id, "accepted", user)


@api.post("/tasks/{task_id}/done")
def done_task(task_id: str, db: Session = Depends(get_db), user: Principal = Depends(current)):
    return _task_status(db, task_id, "done", user)


class CheckinIn(BaseModel):
    worker_id: str | None = None            # staff only; a worker's own id comes from the token
    manhole_id: str
    task_id: str | None = None
    ts: datetime | None = None              # real scan time (kept for scans queued offline)
    lat: float | None = None
    lon: float | None = None
    expected_out_at: datetime | None = None  # default: check-in + 45 min
    source: Literal["qr", "manual"] = "qr"
    created_offline: bool = False


def visit_out(db: Session, v: SiteVisit, with_manhole: bool = True) -> dict:
    w = db.get(Worker, v.worker_id)
    end = v.checkout_at or utcnow()
    d = {"visit_id": v.id, "worker_id": v.worker_id, "worker_name": w.name if w else None,
         "worker_phone": w.phone if w else None, "manhole_id": v.manhole_id, "task_id": v.task_id,
         "checkin_at": iso(v.checkin_at), "checkin_lat": v.checkin_lat, "checkin_lon": v.checkin_lon,
         "expected_out_at": iso(v.expected_out_at), "checkout_at": iso(v.checkout_at), "status": v.status,
         "minutes_on_site": max(0, int((end - v.checkin_at).total_seconds() // 60)),
         "source": v.source, "created_offline": v.created_offline,
         "last_lat": v.last_lat, "last_lon": v.last_lon, "last_accuracy_m": v.last_accuracy_m,
         "last_location_at": iso(v.last_location_at), "distance_m": None}
    mh = db.get(Manhole, v.manhole_id)
    if mh and mh.lat is not None and v.last_lat is not None:
        d["distance_m"] = round(distance_m(mh.lat, mh.lon, v.last_lat, v.last_lon), 1)
    if with_manhole and mh:
        m = manhole_out(db, mh, for_worker=True)
        d["manhole"] = {"name": m["name"], "status": m["status"], "lat": m["lat"], "lon": m["lon"],
                        "open_alerts": m["open_alerts"], "latest": m["latest"]}
    return d


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    import math
    r = 6371000.0
    p1, p2 = math.radians(lat1), math.radians(lat2)
    dp, dl = p2 - p1, math.radians(lon2 - lon1)
    a = math.sin(dp / 2) ** 2 + math.cos(p1) * math.cos(p2) * math.sin(dl / 2) ** 2
    return 2 * r * math.asin(math.sqrt(a))


def _open_visit(db: Session, worker_id: str) -> SiteVisit | None:
    return db.scalar(select(SiteVisit).where(SiteVisit.worker_id == worker_id, SiteVisit.status.in_(visits.OPEN))
                     .order_by(SiteVisit.checkin_at.desc()).limit(1))


def _checkout(db: Session, v: SiteVisit, at: datetime | None) -> None:
    v.checkout_at = max(at or utcnow(), v.checkin_at)
    v.status = "out"
    visits.close_overdue_alert(db, v)


@api.post("/checkins")
def checkin(body: CheckinIn, db: Session = Depends(get_db), user: Principal = Depends(current)):
    get_mh(db, body.manhole_id)
    worker_id = body.worker_id if user.is_staff else user.id
    if not worker_id or not db.get(Worker, worker_id):
        raise HTTPException(404, "unknown worker")
    at = min(to_naive_utc(body.ts) or utcnow(), utcnow())
    v = _open_visit(db, worker_id)
    if v and v.manhole_id == body.manhole_id:
        pass  # same manhole scanned again (or an offline retry): keep the open visit
    else:
        if v:  # still checked in somewhere else: close that visit first
            _checkout(db, v, at)
        exp = to_naive_utc(body.expected_out_at) or at + timedelta(minutes=45)
        exp = min(max(exp, at + timedelta(minutes=5)), at + timedelta(hours=8))
        v = SiteVisit(worker_id=worker_id, manhole_id=body.manhole_id, task_id=body.task_id, checkin_at=at,
                      checkin_lat=body.lat, checkin_lon=body.lon, expected_out_at=exp,
                      status="on_site",
                      source=body.source, created_offline=body.created_offline)
        db.add(v)
        if body.task_id and (t := db.get(Task, body.task_id)) and t.status in ("assigned", "accepted"):
            t.status = "checked_in"
        audit(db, user.id, "checkin", body.manhole_id, worker_id=worker_id, task_id=body.task_id,
              source=body.source, offline=body.created_offline)
    db.commit()
    if v.status == "on_site" and v.expected_out_at < utcnow():  # an old offline scan already past its time
        visits.check_overdue(db)
        db.refresh(v)
    open_alerts = db.scalars(select(Alert).where(Alert.manhole_id == body.manhole_id, Alert.status != "closed")).all()
    return {"ok": True, **visit_out(db, v), "open_alerts": [alert_out(a) for a in open_alerts],
            "note": "Arrival recorded. This is not permission to enter.", "safety": SAFETY_FOOTER}


class CheckoutIn(BaseModel):
    ts: datetime | None = None


@api.post("/checkins/{visit_id}/checkout")
def checkout(visit_id: int, body: CheckoutIn = Body(default_factory=CheckoutIn), db: Session = Depends(get_db),
             user: Principal = Depends(current)):
    v = db.get(SiteVisit, visit_id)
    if not v or (not user.is_staff and v.worker_id != user.id):
        raise HTTPException(404, "unknown visit")
    if v.status != "out":
        _checkout(db, v, min(to_naive_utc(body.ts) or utcnow(), utcnow()))
        audit(db, user.id, "checkout", v.manhole_id, worker_id=v.worker_id, visit_id=v.id)
        db.commit()
    return {"ok": True, **visit_out(db, v)}


@api.get("/site-visits/mine")
def my_visit(db: Session = Depends(get_db), user: Principal = Depends(current)):
    v = _open_visit(db, user.id)
    if not v:
        return {"visit": None}
    open_alerts = db.scalars(select(Alert).where(Alert.manhole_id == v.manhole_id, Alert.status != "closed")).all()
    return {"visit": visit_out(db, v), "open_alerts": [alert_out(a) for a in open_alerts]}


class LocationIn(BaseModel):
    lat: float = Field(ge=-90, le=90)
    lon: float = Field(ge=-180, le=180)
    accuracy_m: float | None = Field(default=None, ge=0)
    ts: datetime | None = None
    source: Literal["gps", "network", "last_known"] = "gps"


@api.post("/site-visits/{visit_id}/location")
def post_location(visit_id: int, body: LocationIn, db: Session = Depends(get_db), user: Principal = Depends(current)):
    v = db.get(SiteVisit, visit_id)
    if not v or v.worker_id != user.id:
        raise HTTPException(404, "unknown visit")
    if v.status not in visits.OPEN:
        raise HTTPException(409, "visit is closed")
    at = min(to_naive_utc(body.ts) or utcnow(), utcnow())
    if v.last_location_at and (at - v.last_location_at).total_seconds() < 15:
        return {"ok": True, "stored": False, **visit_out(db, v, with_manhole=False)}  # at most one point / 15 s
    db.add(VisitLocation(visit_id=v.id, ts=at, lat=body.lat, lon=body.lon, accuracy_m=body.accuracy_m,
                         source=body.source))
    v.last_lat, v.last_lon, v.last_accuracy_m, v.last_location_at = body.lat, body.lon, body.accuracy_m, at
    db.commit()
    return {"ok": True, "stored": True, **visit_out(db, v, with_manhole=False)}


@api.get("/site-visits/{visit_id}/locations")
def visit_locations(visit_id: int, db: Session = Depends(get_db), user: Principal = Depends(staff)):
    if not db.get(SiteVisit, visit_id):
        raise HTTPException(404, "unknown visit")
    pts = db.scalars(select(VisitLocation).where(VisitLocation.visit_id == visit_id).order_by(VisitLocation.ts)).all()
    return [{"ts": iso(p.ts), "lat": p.lat, "lon": p.lon, "accuracy_m": p.accuracy_m, "source": p.source} for p in pts]


@api.get("/site-visits")
def list_visits(status: str = "all", since: datetime | None = None, manhole_id: str | None = None,
                limit: int = 200, db: Session = Depends(get_db), user: Principal = Depends(staff)):
    """status: on_site | overdue | out | open (on_site + overdue) | all"""
    q = select(SiteVisit).order_by(SiteVisit.checkin_at.desc()).limit(min(max(limit, 1), 1000))
    if status == "open":
        q = q.where(SiteVisit.status.in_(visits.OPEN))
    elif status != "all":
        q = q.where(SiteVisit.status == status)
    if since:
        q = q.where(SiteVisit.checkin_at >= to_naive_utc(since))
    if manhole_id:
        q = q.where(SiteVisit.manhole_id == manhole_id)
    return [visit_out(db, v) for v in db.scalars(q).all()]


class EmergencyIn(BaseModel):
    worker_id: str | None = None
    manhole_id: str | None = None
    ts: datetime | None = None
    lat: float | None = None
    lon: float | None = None


@api.post("/emergency")
def emergency(body: EmergencyIn, db: Session = Depends(get_db), user: Principal = Depends(current)):
    worker_id = body.worker_id if user.is_staff else user.id
    w = db.get(Worker, worker_id) if worker_id else None
    if not w:
        raise HTTPException(404, "unknown worker")
    v = _open_visit(db, w.id)
    mh_id = body.manhole_id or (v.manhole_id if v else None)
    lat, lon = body.lat, body.lon
    if lat is None and v and v.checkin_lat is not None:
        lat, lon = v.checkin_lat, v.checkin_lon
    if lat is None and mh_id and (mh := db.get(Manhole, mh_id)) and mh.lat is not None:
        lat, lon = mh.lat, mh.lon
    e = Emergency(worker_id=w.id, manhole_id=mh_id, ts=to_naive_utc(body.ts) or utcnow(), lat=lat, lon=lon)
    db.add(e)
    where = mh_id or (f"{lat:.5f},{lon:.5f}" if lat is not None else "UNKNOWN PLACE")
    body_txt = f"\U0001F6A8 SAFESEWER SOS: {w.name.upper()} ({w.id}, {w.phone}) NEEDS HELP AT {where}. CALL NOW."
    phones = supervisor_phones(w)
    statuses = [send_sms(db, p, body_txt).status for p in phones]
    audit(db, w.id, "emergency", mh_id or "", lat=lat, lon=lon)
    db.commit()
    return {"ok": True, "emergency_id": e.id, "manhole_id": mh_id, "lat": lat, "lon": lon,
            "sms_status": statuses[0] if statuses else "none"}


def emergency_out(e: Emergency, w: Worker | None = None) -> dict:
    return {"id": e.id, "worker_id": e.worker_id, "worker_name": w.name if w else None,
            "worker_phone": w.phone if w else None, "manhole_id": e.manhole_id, "ts": iso(e.ts), "lat": e.lat,
            "lon": e.lon, "status": e.status}


@api.get("/emergencies")
def list_emergencies(status: str | None = None, db: Session = Depends(get_db), user: Principal = Depends(staff)):
    q = select(Emergency).order_by(Emergency.id.desc()).limit(50)
    if status:
        q = q.where(Emergency.status == status)
    return [emergency_out(e, db.get(Worker, e.worker_id)) for e in db.scalars(q).all()]


class ResolveIn(BaseModel):
    by: str = "supervisor"
    note: str = ""


@api.post("/emergencies/{emergency_id}/resolve")
def resolve_emergency(emergency_id: int, body: ResolveIn = Body(default_factory=ResolveIn),
                      db: Session = Depends(get_db), user: Principal = Depends(staff)):
    e = db.get(Emergency, emergency_id)
    if not e:
        raise HTTPException(404, "unknown emergency")
    e.status = "resolved"
    audit(db, user.id, "emergency_resolved", str(e.id), note=body.note)
    db.commit()
    return emergency_out(e, db.get(Worker, e.worker_id))


# ---------- network, methane, compare, suggestions ----------
@api.get("/network/first-change")
def first_change(window_min: int = 60, db: Session = Depends(get_db), user: Principal = Depends(staff)):
    return analytics.first_change(db, window_min)


@api.get("/methane/hotspots")
def hotspots(hours: int = 24, db: Session = Depends(get_db), user: Principal = Depends(staff)):
    return analytics.methane_hotspots(db, hours)


@api.get("/methane/events")
def methane_events(db: Session = Depends(get_db), user: Principal = Depends(staff)):
    rows = db.scalars(select(MethaneEvent).order_by(MethaneEvent.id.desc()).limit(200)).all()
    return {"note": "Raw MQ-4 trend events, not methane concentration.",
            "events": [{"id": e.id, "manhole_id": e.manhole_id, "started_at": iso(e.started_at),
                        "ended_at": iso(e.ended_at), "peak_mq4_raw": e.peak_mq4_raw,
                        "baseline_mq4_raw": e.baseline_mq4_raw, "simulated": e.simulated} for e in rows]}


def parse_interval(v: str) -> tuple[datetime, datetime]:
    try:
        f, t = v.split("/")
        return to_naive_utc(datetime.fromisoformat(f.replace("Z", "+00:00"))), \
            to_naive_utc(datetime.fromisoformat(t.replace("Z", "+00:00")))
    except ValueError:
        raise HTTPException(400, "intervals must be FROM/TO in ISO format")


@api.get("/compare")
def compare(manhole_id: str, before: str | None = None, after: str | None = None, at: datetime | None = None,
            window_h: float = 2, db: Session = Depends(get_db), user: Principal = Depends(staff)):
    """Before/after comparison. Either before=FROM/TO&after=FROM/TO, or at= (default: the last finished
    task for that manhole) with window_h hours on each side."""
    mh = get_mh(db, manhole_id)
    if before and after:
        return analytics.compare(db, mh, parse_interval(before), parse_interval(after))
    at_ = to_naive_utc(at)
    if at_ is None:
        t = db.scalar(select(Task).where(Task.manhole_id == manhole_id, Task.done_at.is_not(None))
                      .order_by(Task.done_at.desc()).limit(1))
        if not t:
            raise HTTPException(400, "give before= and after=, or at=, or finish a task for this manhole first")
        at_ = t.done_at
    w = timedelta(hours=window_h)
    return analytics.compare(db, mh, (at_ - w, at_), (at_, at_ + w))


@api.get("/suggestions")
def suggestions(manhole_id: str, db: Session = Depends(get_db), user: Principal = Depends(staff)):
    get_mh(db, manhole_id)
    return analytics.suggestions(db, manhole_id)


# ---------- devices, audit, exports ----------
@api.get("/devices")
def devices(db: Session = Depends(get_db), user: Principal = Depends(staff)):
    now = utcnow()
    out = []
    for d in db.scalars(select(Device).order_by(Device.id)).all():
        age = (now - d.last_seen).total_seconds() if d.last_seen else None
        out.append({"id": d.id, "manhole_id": d.manhole_id, "simulated": d.simulated, "fw": d.fw,
                    "last_seen": iso(d.last_seen), "online": age is not None and age <= settings.offline_after_s,
                    "battery_v": d.battery_v, "rssi_dbm": d.rssi_dbm, "uptime_s": d.uptime_s,
                    "missed_readings": d.missed_readings,
                    # null health = firmware did not send it (or simulated). No data at all = see "online".
                    "health": d.health, "health_at": iso(d.health_at)})
    return out


@api.get("/audit")
def audit_list(limit: int = 200, db: Session = Depends(get_db), user: Principal = Depends(staff)):
    return [{"ts": iso(a.ts), "actor": a.actor, "action": a.action, "target": a.target, "detail": a.detail}
            for a in db.scalars(select(AuditLog).order_by(AuditLog.id.desc()).limit(limit)).all()]


class AuditIn(BaseModel):
    action: str
    target: str = ""
    detail: dict = {}
    actor: str = "dashboard"


@api.post("/audit")
def audit_post(body: AuditIn, db: Session = Depends(get_db), user: Principal = Depends(staff)):
    db.add(AuditLog(actor=user.id, action=body.action, target=body.target, detail=body.detail))
    db.commit()
    return {"ok": True}


@api.get("/config/limits")
def limits():
    from . import config as C
    return {"gas_rise_above_baseline_raw": {g: {"warning": w, "danger": d} for g, (w, d) in C.GAS_RISE_LIMITS.items()},
            "water_level_fraction_of_depth": {"warning": C.WATER_LIMITS[0], "danger": C.WATER_LIMITS[1]},
            "stagnant": {"min_level_fraction": C.STAGNANT_MIN_LEVEL_FRAC, "window_min": settings.stagnant_window_min,
                         "max_change_cm": C.STAGNANT_MAX_CHANGE_CM},
            "low_battery_v": C.LOW_BATTERY_V, "offline_after_s": settings.offline_after_s,
            "note": "Fixed by the team. Raw ADC trends, not ppm. Never learned automatically."}


class SmsTestIn(BaseModel):
    to: str | None = None


@api.post("/sms/test")
def sms_test(body: SmsTestIn = Body(default_factory=SmsTestIn), db: Session = Depends(get_db), user: Principal = Depends(staff)):
    """Send one test SMS (default: supervisor phone). Check the result at GET /deliveries."""
    d = send_sms(db, body.to or settings.supervisor_phone, "SafeSewer test message. No action needed.")
    audit(db, user.id, "sms_test", d.to)
    db.commit()
    return {"ok": True, "delivery_id": d.id, "status": d.status, "provider": settings.sms_provider}


@api.get("/sms/status")
def sms_status(db: Session = Depends(get_db), user: Principal = Depends(staff)):
    """Is real SMS configured? Never returns the URL, user name or password themselves."""
    from .notify import _provider_ready
    last = db.scalar(select(AlertDelivery).where(AlertDelivery.channel == "sms").order_by(AlertDelivery.id.desc()).limit(1))
    return {"provider": settings.sms_provider, "ready": _provider_ready(),
            "gateway_url_set": bool(settings.sms_gateway_url), "user_set": bool(settings.sms_gateway_user),
            "pass_set": bool(settings.sms_gateway_pass), "fast2sms_key_set": bool(settings.fast2sms_api_key),
            "supervisor_phone_set": not is_blocked(settings.supervisor_phone),
            "last_delivery": {"status": last.status, "at": iso(last.created_at), "error": last.error} if last else None}


DB_TABLES = {"site_visits": (SiteVisit, "id"), "visit_locations": (VisitLocation, "id"),
             "emergencies": (Emergency, "id"), "sms_deliveries": (AlertDelivery, "id"), "workers": (Worker, "created_at"),
             "alerts": (Alert, "pk"), "audit": (AuditLog, "id"), "sensor_readings": (Reading, "ts")}
DB_HIDDEN = {"workers": {"pin_hash", "push_token"}}


def mask_phone(p):
    d = "".join(c for c in str(p or "") if c.isdigit())
    return p if len(d) < 6 else f"{p[:3]}{'*' * max(0, len(p) - 6)}{p[-3:]}"


@api.get("/db/recent")
def db_recent(table: str, limit: int = 50, db: Session = Depends(get_db), user: Principal = Depends(staff)):
    """Newest stored rows of one table, columns as in the database (for the dashboard's Database page).
    Never returns PIN hashes or push tokens; SMS phone numbers are masked."""
    if table not in DB_TABLES:
        raise HTTPException(422, f"table must be one of {sorted(DB_TABLES)}")
    model, order = DB_TABLES[table]
    cols = [c.name for c in model.__table__.columns if c.name not in DB_HIDDEN.get(table, set())]
    col = getattr(model, order)
    rows = db.scalars(select(model).order_by(col.desc().nulls_last() if hasattr(col, "desc") else col)
                      .limit(min(max(limit, 1), 200))).all()
    out = []
    for r in rows:
        row = {}
        for c in cols:
            v = getattr(r, c)
            if isinstance(v, datetime):
                v = iso(v)
            if table == "sms_deliveries" and c == "to":
                v = mask_phone(v)
            if table == "sms_deliveries" and c == "body" and v:
                import re
                v = re.sub(r"\+?\d[\d ]{8,14}\d", lambda m: mask_phone(m.group(0)), v)
            row[c] = v
        out.append(row)
    return {"table": model.__tablename__ if table != "sms_deliveries" else "alert_deliveries",
            "columns": cols, "rows": out}


def security_status() -> dict:
    from .notify import _provider_ready
    return {"device_keys_default": settings.device_keys.replace(" ", "") == DEFAULT_DEVICE_KEYS,
            "sms_provider": settings.sms_provider, "sms_ready": _provider_ready(),
            "supervisor_phone_set": not is_blocked(settings.supervisor_phone),
            "app_secret_set": bool(settings.app_secret), "admin_password_set": bool(settings.admin_password)}


@api.get("/config/security")
def config_security(user: Principal = Depends(staff)):
    """Which settings are still demo defaults. Never returns the values themselves."""
    return security_status()


@api.get("/deliveries")
def deliveries(limit: int = 100, db: Session = Depends(get_db), user: Principal = Depends(staff)):
    return [{"ts": iso(d.created_at), "channel": d.channel, "to": d.to, "body": d.body, "status": d.status,
             "error": d.error}
            for d in db.scalars(select(AlertDelivery).order_by(AlertDelivery.id.desc()).limit(limit)).all()]


@api.get("/export.csv")
def export_csv(manhole_id: str | None = None, hours: int = 24, db: Session = Depends(get_db), user: Principal = Depends(staff)):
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
    audit(db, user.id, "export_csv", manhole_id or "all", hours=hours)
    db.commit()
    return StreamingResponse(iter([buf.getvalue()]), media_type="text/csv",
                             headers={"Content-Disposition": "attachment; filename=safesewer_readings.csv"})


@api.get("/report.pdf")
def report_pdf(db: Session = Depends(get_db), user: Principal = Depends(staff)):
    from .report import build_pdf
    pdf = build_pdf(db, [manhole_out(db, m) for m in db.scalars(select(Manhole).order_by(Manhole.id)).all()])
    audit(db, user.id, "export_pdf")
    db.commit()
    return Response(pdf, media_type="application/pdf",
                    headers={"Content-Disposition": "attachment; filename=safesewer_report.pdf"})


# ---------- simulator (removed) ----------
@api.get("/sim/status")
def sim_status(user: Principal = Depends(staff)):
    """Kept so older dashboards don't break. All data now comes from the two real nodes."""
    return {"enabled": False, "scenario": None, "target": None, "tick": 0, "nodes": []}


@app.get("/health")
def health():
    return {"ok": True}


app.include_router(api)
