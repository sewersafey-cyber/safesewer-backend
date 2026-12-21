from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, Index, DateTime, Float, ForeignKey, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from .db import Base


def utcnow() -> datetime:
    return datetime.now(timezone.utc).replace(tzinfo=None)


class Manhole(Base):
    __tablename__ = "manholes"
    id: Mapped[str] = mapped_column(String(20), primary_key=True)  # MH-PN-001
    name: Mapped[str] = mapped_column(String(100))
    area: Mapped[str] = mapped_column(String(100), default="")
    # Filled from the node's GPS fix (or set by an admin). Null = no location yet.
    lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    lon: Mapped[float | None] = mapped_column(Float, nullable=True)
    depth_cm: Mapped[float] = mapped_column(Float, default=150.0)
    downstream_id: Mapped[str | None] = mapped_column(String(20), nullable=True)


class Device(Base):
    __tablename__ = "devices"
    id: Mapped[str] = mapped_column(String(20), primary_key=True)  # SS-PN-001
    manhole_id: Mapped[str] = mapped_column(ForeignKey("manholes.id"))
    simulated: Mapped[bool] = mapped_column(Boolean, default=False)
    fw: Mapped[str | None] = mapped_column(String(20), nullable=True)
    last_seen: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    last_seq: Mapped[int | None] = mapped_column(Integer, nullable=True)
    missed_readings: Mapped[int] = mapped_column(Integer, default=0)
    battery_v: Mapped[float | None] = mapped_column(Float, nullable=True)
    rssi_dbm: Mapped[int | None] = mapped_column(Integer, nullable=True)
    uptime_s: Mapped[int | None] = mapped_column(Integer, nullable=True)
    health: Mapped[dict | None] = mapped_column(JSON, nullable=True)        # latest firmware self-check
    health_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Reading(Base):
    __tablename__ = "sensor_readings"
    __table_args__ = (Index("ix_readings_manhole_ts", "manhole_id", "ts"),)
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    device_id: Mapped[str] = mapped_column(ForeignKey("devices.id"), index=True)
    manhole_id: Mapped[str] = mapped_column(ForeignKey("manholes.id"), index=True)
    seq: Mapped[int] = mapped_column(Integer)
    ts: Mapped[datetime] = mapped_column(DateTime, index=True)
    ts_from_server: Mapped[bool] = mapped_column(Boolean, default=False)
    simulated: Mapped[bool] = mapped_column(Boolean, default=False)
    mq136: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mq7: Mapped[int | None] = mapped_column(Integer, nullable=True)
    mq4: Mapped[int | None] = mapped_column(Integer, nullable=True)
    gas_warm: Mapped[bool] = mapped_column(Boolean, default=True)
    water_distance_cm: Mapped[float | None] = mapped_column(Float, nullable=True)
    water_level_cm: Mapped[float | None] = mapped_column(Float, nullable=True)
    temp_c: Mapped[float | None] = mapped_column(Float, nullable=True)
    rh_pct: Mapped[float | None] = mapped_column(Float, nullable=True)
    lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    lon: Mapped[float | None] = mapped_column(Float, nullable=True)
    battery_v: Mapped[float | None] = mapped_column(Float, nullable=True)
    rssi_dbm: Mapped[int | None] = mapped_column(Integer, nullable=True)
    relayed_by: Mapped[str | None] = mapped_column(String(20), nullable=True)
    lora_rssi_dbm: Mapped[int | None] = mapped_column(Integer, nullable=True)
    lora_snr_db: Mapped[float | None] = mapped_column(Float, nullable=True)
    health: Mapped[dict | None] = mapped_column(JSON, nullable=True)


class Alert(Base):
    __tablename__ = "alerts"
    pk: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    manhole_id: Mapped[str] = mapped_column(ForeignKey("manholes.id"), index=True)
    type: Mapped[str] = mapped_column(String(30))
    level: Mapped[str] = mapped_column(String(10))
    detail: Mapped[str] = mapped_column(Text, default="")
    sensor: Mapped[str | None] = mapped_column(String(20), nullable=True)
    simulated: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    status: Mapped[str] = mapped_column(String(15), default="open")
    acknowledged_by: Mapped[str | None] = mapped_column(String(40), nullable=True)
    acknowledged_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class AlertDelivery(Base):
    __tablename__ = "alert_deliveries"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    alert_pk: Mapped[int | None] = mapped_column(Integer, nullable=True)
    channel: Mapped[str] = mapped_column(String(10))  # sms / push
    to: Mapped[str] = mapped_column(String(40))
    body: Mapped[str] = mapped_column(Text)
    status: Mapped[str] = mapped_column(String(20))  # sent / logged_only / failed
    error: Mapped[str | None] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class MethaneEvent(Base):
    __tablename__ = "methane_events"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    manhole_id: Mapped[str] = mapped_column(ForeignKey("manholes.id"), index=True)
    started_at: Mapped[datetime] = mapped_column(DateTime)
    ended_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    peak_mq4_raw: Mapped[int] = mapped_column(Integer)
    baseline_mq4_raw: Mapped[int] = mapped_column(Integer)
    simulated: Mapped[bool] = mapped_column(Boolean, default=False)


class Worker(Base):
    __tablename__ = "workers"
    id: Mapped[str] = mapped_column(String(20), primary_key=True)
    name: Mapped[str] = mapped_column(String(100))
    phone: Mapped[str] = mapped_column(String(20))
    lang: Mapped[str] = mapped_column(String(2), default="mr")
    supervisor_phone: Mapped[str] = mapped_column(String(20))
    pin_hash: Mapped[str | None] = mapped_column(String(200), nullable=True)  # pbkdf2, never the plain PIN
    push_token: Mapped[str | None] = mapped_column(Text, nullable=True)
    push_provider: Mapped[str | None] = mapped_column(String(10), nullable=True)
    active: Mapped[bool | None] = mapped_column(Boolean, default=True, nullable=True)  # False = blocked by admin
    source: Mapped[str | None] = mapped_column(String(20), default="admin", nullable=True)  # admin / self_signup / seed
    created_at: Mapped[datetime | None] = mapped_column(DateTime, default=utcnow, nullable=True)


class StaffUser(Base):
    """Website users (admin / supervisor). Passwords stored as PBKDF2 hashes."""
    __tablename__ = "staff_users"
    id: Mapped[str] = mapped_column(String(20), primary_key=True)  # U-001
    username: Mapped[str] = mapped_column(String(60), unique=True)
    name: Mapped[str] = mapped_column(String(100))
    role: Mapped[str] = mapped_column(String(15))  # admin / supervisor
    password_hash: Mapped[str] = mapped_column(String(200))


class Task(Base):
    __tablename__ = "work_orders"
    id: Mapped[str] = mapped_column(String(20), primary_key=True)  # TK-0001
    manhole_id: Mapped[str] = mapped_column(ForeignKey("manholes.id"))
    worker_id: Mapped[str] = mapped_column(ForeignKey("workers.id"), index=True)
    type: Mapped[str] = mapped_column(String(30))
    title_key: Mapped[str] = mapped_column(String(60))
    status: Mapped[str] = mapped_column(String(15), default="assigned")
    due_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    assigned_by: Mapped[str] = mapped_column(String(40))
    note: Mapped[str] = mapped_column(Text, default="")
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    done_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)


class Checkin(Base):
    __tablename__ = "worker_checkins"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    worker_id: Mapped[str] = mapped_column(ForeignKey("workers.id"))
    manhole_id: Mapped[str] = mapped_column(ForeignKey("manholes.id"))
    task_id: Mapped[str | None] = mapped_column(String(20), nullable=True)
    ts: Mapped[datetime] = mapped_column(DateTime)
    lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    lon: Mapped[float | None] = mapped_column(Float, nullable=True)


class Emergency(Base):
    __tablename__ = "emergencies"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    worker_id: Mapped[str] = mapped_column(ForeignKey("workers.id"))
    manhole_id: Mapped[str | None] = mapped_column(String(20), nullable=True)
    ts: Mapped[datetime] = mapped_column(DateTime)
    lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    lon: Mapped[float | None] = mapped_column(Float, nullable=True)
    status: Mapped[str] = mapped_column(String(15), default="open")


class Score(Base):
    """DRP and SHI results posted by the DRP/SHI module (Rushikesh)."""
    __tablename__ = "scores"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    manhole_id: Mapped[str] = mapped_column(ForeignKey("manholes.id"), index=True)
    computed_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)
    payload: Mapped[dict] = mapped_column(JSON)


class AuditLog(Base):
    __tablename__ = "audit_logs"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    ts: Mapped[datetime] = mapped_column(DateTime, default=utcnow, index=True)
    actor: Mapped[str] = mapped_column(String(40))
    action: Mapped[str] = mapped_column(String(40))
    target: Mapped[str] = mapped_column(String(60), default="")
    detail: Mapped[dict] = mapped_column(JSON, default=dict)


class SiteVisit(Base):
    """One cleaner visit to one manhole: QR check-in -> check-out (or overdue). Replaces worker_checkins."""
    __tablename__ = "site_visits"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    worker_id: Mapped[str] = mapped_column(ForeignKey("workers.id"), index=True)
    manhole_id: Mapped[str] = mapped_column(ForeignKey("manholes.id"), index=True)
    task_id: Mapped[str | None] = mapped_column(String(20), nullable=True)
    checkin_at: Mapped[datetime] = mapped_column(DateTime)
    checkin_lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    checkin_lon: Mapped[float | None] = mapped_column(Float, nullable=True)
    expected_out_at: Mapped[datetime] = mapped_column(DateTime)
    checkout_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    status: Mapped[str] = mapped_column(String(10), default="on_site", index=True)  # on_site / out / overdue
    source: Mapped[str] = mapped_column(String(10), default="qr")  # qr / manual
    created_offline: Mapped[bool] = mapped_column(Boolean, default=False)
    overdue_alert_pk: Mapped[int | None] = mapped_column(Integer, nullable=True)
    last_lat: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_lon: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_accuracy_m: Mapped[float | None] = mapped_column(Float, nullable=True)
    last_location_at: Mapped[datetime | None] = mapped_column(DateTime, nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime, default=utcnow)


class VisitLocation(Base):
    """Phone location trail during a site visit (GPS, network or last known)."""
    __tablename__ = "visit_locations"
    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    visit_id: Mapped[int] = mapped_column(ForeignKey("site_visits.id"), index=True)
    ts: Mapped[datetime] = mapped_column(DateTime)
    lat: Mapped[float] = mapped_column(Float)
    lon: Mapped[float] = mapped_column(Float)
    accuracy_m: Mapped[float | None] = mapped_column(Float, nullable=True)
    source: Mapped[str] = mapped_column(String(12), default="gps")  # gps / network / last_known
