from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.main import app
from test_api import admin_login

K2 = {"X-Device-Key": "dev-key-002"}
T1 = datetime(2031, 3, 1, 10, 0, tzinfo=timezone.utc)


def worker(c):
    lg = c.post("/api/v1/auth/login", json={"phone": "9876543210", "pin": "1234"}).json()
    return {"Authorization": f"Bearer {lg['token']}"}


def close_open(c, W):
    v = c.get("/api/v1/site-visits/mine", headers=W).json()["visit"]
    if v:
        c.post(f"/api/v1/checkins/{v['visit_id']}/checkout", headers=W)


def r2(seq, minutes, dist):
    return {"device_id": "SS-PN-002", "seq": seq, "ts": (T1 + timedelta(minutes=minutes)).isoformat(),
            "gas_raw": {"mq136": 600, "mq7": 480, "mq4": 900}, "gas_warm": False, "water_distance_cm": dist}


def test_checkin_checkout_and_listing():
    with TestClient(app) as c:
        admin_login(c)
        W = worker(c)
        close_open(c, W)
        r = c.post("/api/v1/checkins", headers=W, json={"manhole_id": "MH-PN-001", "lat": 18.5, "lon": 73.8}).json()
        vid = r["visit_id"]
        assert r["status"] == "on_site" and r["worker_id"] == "W-001" and r["source"] == "qr"
        assert r["note"].startswith("Arrival recorded")
        # scanning again keeps the same visit
        assert c.post("/api/v1/checkins", headers=W, json={"manhole_id": "MH-PN-001"}).json()["visit_id"] == vid
        mine = c.get("/api/v1/site-visits/mine", headers=W).json()["visit"]
        assert mine["visit_id"] == vid and mine["manhole"]["name"]
        on = c.get("/api/v1/site-visits?status=on_site").json()
        assert any(v["visit_id"] == vid and v["worker_name"] and v["worker_phone"] for v in on)
        assert c.get("/api/v1/site-visits", headers=W).status_code == 403
        out = c.post(f"/api/v1/checkins/{vid}/checkout", headers=W).json()
        assert out["status"] == "out" and out["checkout_at"]
        assert c.get("/api/v1/site-visits/mine", headers=W).json()["visit"] is None


def test_overdue_raises_alert_and_checkout_closes_it():
    with TestClient(app) as c:
        admin_login(c)
        W = worker(c)
        close_open(c, W)
        past = (datetime.now(timezone.utc) - timedelta(minutes=60)).isoformat()
        r = c.post("/api/v1/checkins", headers=W, json={"manhole_id": "MH-PN-001", "ts": past,
                                                         "created_offline": True}).json()
        assert r["status"] == "overdue" and r["created_offline"]
        al = [a for a in c.get("/api/v1/alerts?manhole_id=MH-PN-001").json() if a["type"] == "worker_overdue"
              and a["status"] != "closed"]
        assert al and al[0]["level"] == "danger" and al[0]["message_key"] == "alert.worker_overdue.danger"
        assert any("CLEANER NOT OUT" in d["body"] for d in c.get("/api/v1/deliveries").json())
        c.post(f"/api/v1/checkins/{r['visit_id']}/checkout", headers=W)
        al = [a for a in c.get("/api/v1/alerts?manhole_id=MH-PN-001").json() if a["type"] == "worker_overdue"
              and a["status"] != "closed"]
        assert not al


def test_sms_to_cleaner_on_site_and_sos_uses_visit():
    with TestClient(app) as c:
        admin_login(c)
        W = worker(c)
        close_open(c, W)
        c.post("/api/v1/readings", json=r2(90001, 0, 140.0), headers=K2)
        r = c.post("/api/v1/checkins", headers=W, json={"manhole_id": "MH-PN-002", "lat": 18.6, "lon": 73.9}).json()
        assert c.post("/api/v1/readings", json=r2(90002, 1, 20.0), headers=K2).status_code == 200
        bodies = [d["body"] for d in c.get("/api/v1/deliveries").json()]
        assert any(b.startswith("\u26a0 SAFESEWER DANGER - MH-PN-002: WATER RISING. IF INSIDE, COME OUT NOW. DO NOT GO DOWN") for b in bodies)
        assert c.post("/api/v1/readings", json=r2(90003, 2, 140.0), headers=K2).status_code == 200
        bodies = [d["body"] for d in c.get("/api/v1/deliveries").json()]
        assert "SAFESEWER - MH-PN-002: READINGS BACK TO NORMAL. ASK YOUR SUPERVISOR BEFORE GOING DOWN." in bodies
        e = c.post("/api/v1/emergency", headers=W, json={}).json()
        assert e["manhole_id"] == "MH-PN-002" and e["lat"] == 18.6
        em = c.get("/api/v1/emergencies").json()[0]
        assert em["worker_name"] and em["manhole_id"] == "MH-PN-002"
        assert any("SAFESEWER SOS" in d["body"] for d in c.get("/api/v1/deliveries").json())
        c.post(f"/api/v1/checkins/{r['visit_id']}/checkout", headers=W)
