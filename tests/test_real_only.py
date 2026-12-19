"""Real data from the two nodes only: no simulator, no made-up coordinates, old demo data removed."""
from datetime import datetime

from fastapi.testclient import TestClient

from app.cleanup import real_data_only
from app.db import SessionLocal
from app.main import app
from app.models import Alert, Device, Manhole, Reading, Score
from test_api import admin_login

# exactly what the user's NODE_2 sketch sends (19 Dec)
NODE2_PAYLOAD = ('{"device_id":"SS-PN-001","seq":%d,"simulated":false,'
                 '"gas_raw":{"mq136":812,"mq7":455,"mq4":1290},"gas_warm":false,'
                 '"water_distance_cm":%s,"temp_c":27.4,"rh_pct":81.0,"gps":%s,'
                 '"relayed_by":"SS-PN-002","lora_rssi_dbm":-58}')


def test_cleanup_removes_demo_data_and_keeps_real():
    with TestClient(app) as c:
        with SessionLocal() as db:
            db.add(Manhole(id="MH-PN-003", name="demo", area="x", lat=1.0, lon=2.0, depth_cm=150,
                           downstream_id="MH-PN-001"))
            db.add(Device(id="SS-PN-003", manhole_id="MH-PN-003", simulated=True))
            now = datetime(2032, 1, 1)
            db.add(Reading(device_id="SS-PN-003", manhole_id="MH-PN-003", seq=1, ts=now, simulated=True))
            db.add(Reading(device_id="SS-PN-001", manhole_id="MH-PN-001", seq=0, ts=now, simulated=True))
            db.add(Reading(device_id="SS-PN-001", manhole_id="MH-PN-001", seq=77777, ts=now, simulated=False,
                           lat=18.5, lon=73.8))
            db.add(Alert(manhole_id="MH-PN-001", type="water_rise", level="warning", simulated=True))
            db.add(Score(manhole_id="MH-PN-001", payload={"simulated": True}))
            db.commit()
            counts = real_data_only(db)
            assert counts["manholes"] == 1 and counts["readings"] >= 2
            assert db.get(Manhole, "MH-PN-003") is None
            assert db.query(Reading).filter(Reading.simulated.is_(True)).count() == 0
            assert db.query(Reading).filter(Reading.seq == 77777).count() == 1  # real reading kept
            assert db.query(Alert).filter(Alert.simulated.is_(True)).count() == 0
            assert (db.get(Manhole, "MH-PN-001").lat, db.get(Manhole, "MH-PN-001").lon) == (18.5, 73.8)
            assert real_data_only(db) == {}  # safe to repeat


def test_node2_sketch_payload_and_gps_location():
    with TestClient(app) as c:
        admin_login(c)
        assert c.get("/api/v1/sim/status").json()["enabled"] is False
        hdr = {"X-Device-Key": "dev-key-002", "Content-Type": "application/json"}
        r = c.post("/api/v1/readings", headers=hdr, content=NODE2_PAYLOAD % (500, "null", '{"fix":false}'))
        assert r.status_code == 200, r.text
        r = c.post("/api/v1/readings", headers=hdr,
                   content=NODE2_PAYLOAD % (501, "63.4", '{"lat":18.531234,"lon":73.847111,"fix":true}'))
        assert r.status_code == 200, r.text
        m = c.get("/api/v1/manholes/MH-PN-001").json()
        assert m["lat"] == 18.531234 and m["lon"] == 73.847111
        with SessionLocal() as db:
            last = db.query(Reading).filter(Reading.device_id == "SS-PN-001", Reading.seq == 501).one()
            assert last.gas_warm is False and last.relayed_by == "SS-PN-002" and last.water_distance_cm == 63.4
        # no gas alert from cold sensors
        assert not [a for a in c.get("/api/v1/alerts?manhole_id=MH-PN-001&status=open").json()
                    if a["type"] == "gas_rise" and a["created_at"] > "2031"]
        p = c.patch("/api/v1/manholes/MH-PN-002", json={"depth_cm": 180, "area": "Akurdi"}).json()
        assert p["depth_cm"] == 180 and p["area"] == "Akurdi"
        assert c.patch("/api/v1/manholes/MH-PN-002", json={"depth_cm": 5}).status_code == 422
