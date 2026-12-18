"""2-node LoRa setup: NODE_2 (SS-PN-002) uploads NODE_1's (SS-PN-001) reading with its own key."""
from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.main import app

T = datetime(2031, 1, 1, tzinfo=timezone.utc)


def r(dev, seq, **kw):
    d = {"device_id": dev, "seq": seq, "ts": (T + timedelta(minutes=10 * seq)).isoformat(),
         "gas_raw": {"mq136": 700, "mq7": 500, "mq4": 900}, "water_distance_cm": 120.0, "battery_v": 8.1}
    d.update(kw)
    return d


def test_relay_and_batch():
    with TestClient(app) as c:
        k2 = {"X-Device-Key": "dev-key-002"}
        # NODE_2 key cannot post NODE_1 data unless it says it relayed it
        assert c.post("/api/v1/readings", json=r("SS-PN-001", 900), headers=k2).status_code == 401
        ok = c.post("/api/v1/readings", headers=k2,
                    json=r("SS-PN-001", 900, relayed_by="SS-PN-002", lora_rssi_dbm=-97, lora_snr_db=7.5))
        assert ok.status_code == 200, ok.text
        # relayed_by must be a gateway whose key matches
        assert c.post("/api/v1/readings", headers={"X-Device-Key": "wrong"},
                      json=r("SS-PN-001", 901, relayed_by="SS-PN-002")).status_code == 401
        # batch: own reading + relayed reading + one with an unknown device
        b = c.post("/api/v1/readings/batch", headers=k2, json={"readings": [
            r("SS-PN-002", 900),
            r("SS-PN-001", 902, relayed_by="SS-PN-002", lora_rssi_dbm=-99),
            r("SS-PN-999", 1, relayed_by="SS-PN-002"),
        ]}).json()
        assert [x["ok"] for x in b["results"]] == [True, True, False] and b["ok"] is False
        # the real node takes over from the simulator flag
        from app.db import SessionLocal
        from app.models import Device, Reading
        with SessionLocal() as db:
            assert db.get(Device, "SS-PN-001").simulated is False
            last = db.query(Reading).filter(Reading.device_id == "SS-PN-001").order_by(Reading.id.desc()).first()
            assert last.relayed_by == "SS-PN-002" and last.lora_rssi_dbm == -99 and last.simulated is False


def test_health_stored_and_saturation_alert():
    H = {"mq136": "saturated", "mq7": "warming", "mq4": "fail", "ultrasonic": "ok", "aht20": "fail",
         "gps": "no_fix", "gps_sats": 4, "lora": "ok", "boot_count": 3}
    with TestClient(app) as c:
        k2 = {"X-Device-Key": "dev-key-002"}
        res = c.post("/api/v1/readings/batch", headers=k2, json={"readings": [
            r("SS-PN-001", 950, relayed_by="SS-PN-002", gas_warm=False, health=H)]}).json()
        assert res["ok"], res
        assert any(a["type"] == "gas_sensor_saturated" and a["level"] == "danger" for a in res["results"][0]["alerts"])
        c.post("/api/v1/auth/admin/login", json={"username": "admin", "password": "test-admin-pw"})
        tok = c.post("/api/v1/auth/admin/login", json={"username": "admin", "password": "test-admin-pw"}).json()["token"]
        c.headers["Authorization"] = f"Bearer {tok}"
        dev = next(d for d in c.get("/api/v1/devices").json() if d["id"] == "SS-PN-001")
        assert dev["health"]["mq4"] == "fail" and dev["health"]["gps_sats"] == 4 and dev["health_at"]
        assert c.get("/api/v1/manholes/MH-PN-001").json()["device_health"]["mq136"] == "saturated"
