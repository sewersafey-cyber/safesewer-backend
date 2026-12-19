from datetime import datetime, timezone

from pydantic import BaseModel, Field
from sqlalchemy.orm import Session

from . import rules
from .models import Alert, Device, Manhole, Reading, utcnow


class GasRaw(BaseModel):
    mq136: int | None = Field(None, ge=0, le=4095)
    mq7: int | None = Field(None, ge=0, le=4095)
    mq4: int | None = Field(None, ge=0, le=4095)


class Gps(BaseModel):
    lat: float | None = None
    lon: float | None = None
    fix: bool = False


class Health(BaseModel):
    """Per-part self-check from the firmware (v0.5.0). Unknown values are kept as text, never rejected."""
    model_config = {"extra": "allow"}
    mq136: str | None = None      # ok | warming | fail | saturated
    mq7: str | None = None
    mq4: str | None = None
    ultrasonic: str | None = None  # ok | fail
    aht20: str | None = None       # ok | fail
    gps: str | None = None         # ok | no_fix | fail
    gps_sats: int | None = None
    lora: str | None = None        # ok | fail
    boot_count: int | None = None


class ReadingIn(BaseModel):
    device_id: str
    seq: int
    ts: datetime | None = None
    simulated: bool = False
    fw: str | None = None
    gas_raw: GasRaw = GasRaw()
    gas_warm: bool = True
    water_distance_cm: float | None = None
    temp_c: float | None = None
    rh_pct: float | None = None
    gps: Gps | None = None
    battery_v: float | None = None
    rssi_dbm: int | None = None
    uptime_s: int | None = None
    # 2-node LoRa setup: NODE_2 (SS-PN-002) uploads NODE_1's packet for it
    relayed_by: str | None = None      # device_id of the gateway node that uploaded this reading
    lora_rssi_dbm: int | None = None   # signal of the LoRa packet as heard by the gateway
    lora_snr_db: float | None = None
    health: Health | None = None


class IngestError(Exception):
    def __init__(self, status: int, msg: str):
        self.status, self.msg = status, msg


def ingest(db: Session, p: ReadingIn) -> tuple[Reading | None, list[Alert]]:
    dev = db.get(Device, p.device_id)
    if not dev:
        raise IngestError(404, f"unknown device {p.device_id}")
    mh = db.get(Manhole, dev.manhole_id)

    # duplicate (same seq resent) -> ignore quietly
    if dev.last_seq is not None and p.seq == dev.last_seq:
        return None, []
    if dev.last_seq is not None and p.seq > dev.last_seq + 1:
        dev.missed_readings += p.seq - dev.last_seq - 1

    if p.ts:
        ts = p.ts.astimezone(timezone.utc).replace(tzinfo=None) if p.ts.tzinfo else p.ts
        from_server = False
    else:
        ts, from_server = utcnow(), True

    level = None
    if p.water_distance_cm is not None:
        level = max(0.0, min(mh.depth_cm, mh.depth_cm - p.water_distance_cm))

    r = Reading(
        device_id=dev.id, manhole_id=mh.id, seq=p.seq, ts=ts, ts_from_server=from_server,
        simulated=p.simulated, relayed_by=p.relayed_by,
        lora_rssi_dbm=p.lora_rssi_dbm, lora_snr_db=p.lora_snr_db,
        health=p.health.model_dump(exclude_none=True) if p.health else None,
        mq136=p.gas_raw.mq136, mq7=p.gas_raw.mq7, mq4=p.gas_raw.mq4, gas_warm=p.gas_warm,
        water_distance_cm=p.water_distance_cm, water_level_cm=level, temp_c=p.temp_c, rh_pct=p.rh_pct,
        lat=p.gps.lat if p.gps and p.gps.fix else None, lon=p.gps.lon if p.gps and p.gps.fix else None,
        battery_v=p.battery_v, rssi_dbm=p.rssi_dbm,
    )
    db.add(r)
    if not p.simulated and dev.simulated:
        dev.simulated = False  # a real node has taken over; the simulator stops for this device
    dev.last_seq, dev.last_seen = p.seq, utcnow()
    dev.battery_v, dev.rssi_dbm, dev.uptime_s = p.battery_v, p.rssi_dbm, p.uptime_s
    if p.fw:
        dev.fw = p.fw
    # The manhole's map position comes from its node's GPS, never from made-up coordinates
    if not p.simulated and r.lat is not None and r.lon is not None:
        mh.lat, mh.lon = r.lat, r.lon
    if p.health:
        dev.health, dev.health_at = p.health.model_dump(exclude_none=True), ts
    db.flush()
    new_alerts = rules.apply(db, r, mh)
    db.commit()
    return r, new_alerts
