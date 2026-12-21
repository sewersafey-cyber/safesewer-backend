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


def test_location_trail_sms_status_and_worker_admin(monkeypatch):
    from app.config import settings
    with TestClient(app) as c:
        admin_login(c)
        W = worker(c)
        close_open(c, W)
        c.patch("/api/v1/manholes/MH-PN-001", json={"lat": 18.5, "lon": 73.8})
        v = c.post("/api/v1/checkins", headers=W, json={"manhole_id": "MH-PN-001"}).json()
        url = f"/api/v1/site-visits/{v['visit_id']}/location"
        r = c.post(url, headers=W, json={"lat": 18.5009, "lon": 73.8, "accuracy_m": 30, "source": "network"}).json()
        assert r["stored"] and 90 < r["distance_m"] < 110 and r["last_accuracy_m"] == 30
        assert c.post(url, headers=W, json={"lat": 18.6, "lon": 73.8}).json()["stored"] is False  # < 15 s
        trail = c.get(f"/api/v1/site-visits/{v['visit_id']}/locations").json()
        assert len(trail) == 1 and trail[0]["source"] == "network"
        assert c.get(f"/api/v1/site-visits/{v['visit_id']}/locations", headers=W).status_code == 403
        c.post(f"/api/v1/checkins/{v['visit_id']}/checkout", headers=W)
        assert c.post(url, headers=W, json={"lat": 18.5, "lon": 73.8}).status_code == 409

        st = c.get("/api/v1/sms/status").json()
        assert st["provider"] == "console" and st["ready"] is False and "gateway_url" not in st

        nw = c.post("/api/v1/workers", json={"name": "Test Cleaner", "phone": "+91 91111 22222", "pin": "4321"}).json()
        assert nw["id"].startswith("W-") and "pin" not in nw and "pin_hash" not in nw
        assert c.post("/api/v1/workers", json={"name": "Dup", "phone": "9111122222", "pin": "1111"}).status_code == 409
        assert c.post("/api/v1/auth/login", json={"phone": "9111122222", "pin": "4321"}).status_code == 200
        c.patch(f"/api/v1/workers/{nw['id']}", json={"pin": "9999", "name": "Renamed"})
        assert c.post("/api/v1/auth/login", json={"phone": "9111122222", "pin": "9999"}).json()["worker"]["name"] == "Renamed"
        assert c.post("/api/v1/workers", headers=W, json={"name": "x", "phone": "9000000001", "pin": "1111"}).status_code == 403
        # the seeded demo number never gets a real SMS, even when a provider is set up
        monkeypatch.setattr(settings, "sms_provider", "android")
        monkeypatch.setattr(settings, "sms_gateway_url", "http://gateway.invalid/message")
        assert c.post("/api/v1/workers/W-001/test-sms").json()["status"] == "blocked_demo_number"


def test_signup_block_and_db_recent():
    from app import main as M
    M.SIGNUP_LIMIT.hits.clear()
    with TestClient(app) as c:
        admin_login(c)
        r = c.post("/api/v1/auth/signup", json={"name": "Self Cleaner", "phone": "+91 92222 33333", "pin": "2468",
                                                "lang": "hi"})
        assert r.status_code == 200, r.text
        body = r.json()
        wid = body["worker"]["id"]
        assert body["token"] and body["worker"]["source"] == "self_signup" and body["worker"]["created_at"]
        assert any("NEW CLEANER SIGNED UP - SELF CLEANER" in d["body"] for d in c.get("/api/v1/deliveries").json())
        assert c.post("/api/v1/auth/signup", json={"name": "Again", "phone": "9222233333", "pin": "1111"}).status_code == 409
        assert c.post("/api/v1/auth/signup", json={"name": "Bad", "phone": "9333344444", "pin": "12"}).status_code == 422
        WS = {"Authorization": f"Bearer {body['token']}"}
        assert c.get("/api/v1/auth/me", headers=WS).json()["id"] == wid
        assert any(w["id"] == wid and w["source"] == "self_signup" for w in c.get("/api/v1/workers").json())
        # admin blocks the fake sign-up: login and old token both refused
        assert c.patch(f"/api/v1/workers/{wid}", json={"active": False}).json()["active"] is False
        assert c.post("/api/v1/auth/login", json={"phone": "9222233333", "pin": "2468"}).status_code == 403
        assert c.get("/api/v1/auth/me", headers=WS).status_code == 403
        c.patch(f"/api/v1/workers/{wid}", json={"active": True})
        assert c.post("/api/v1/auth/login", json={"phone": "9222233333", "pin": "2468"}).status_code == 200
        # sign-up rate limit per IP
        for i in range(10):
            last = c.post("/api/v1/auth/signup", json={"name": f"S{i}", "phone": f"95555000{i:02d}", "pin": "1234"})
        assert last.status_code == 429
        # failed login limit per phone
        for _ in range(10):
            c.post("/api/v1/auth/login", json={"phone": "9222233333", "pin": "0000"})
        assert c.post("/api/v1/auth/login", json={"phone": "9222233333", "pin": "2468"}).status_code == 429
        M.LOGIN_FAIL_LIMIT.hits.clear()
        # database page
        w = c.get("/api/v1/db/recent?table=workers").json()
        assert "pin_hash" not in w["columns"] and "push_token" not in w["columns"] and w["rows"]
        c.post("/api/v1/sms/test", json={"to": "+919444455555"})
        d = c.get("/api/v1/db/recent?table=sms_deliveries&limit=5").json()
        assert d["table"] == "alert_deliveries" and "9444455555" not in str(d["rows"])
        for t in ("site_visits", "visit_locations", "emergencies", "alerts", "audit", "sensor_readings"):
            assert c.get(f"/api/v1/db/recent?table={t}").status_code == 200
        assert c.get("/api/v1/db/recent?table=staff_users").status_code == 422
        assert c.get("/api/v1/db/recent?table=workers", headers=WS).status_code == 403


def test_admin_login_limit_security_check_and_supervisor_fallback(monkeypatch):
    from app import main as M
    from app.config import settings
    M.ADMIN_FAIL_LIMIT.hits.clear()
    with TestClient(app) as c:
        for _ in range(10):
            assert c.post("/api/v1/auth/admin/login", json={"username": "admin", "password": "bad"}).status_code == 401
        assert c.post("/api/v1/auth/admin/login", json={"username": "admin", "password": "test-admin-pw"}).status_code == 429
        M.ADMIN_FAIL_LIMIT.hits.clear()
        admin_login(c)
        sec = c.get("/api/v1/config/security").json()
        assert sec["device_keys_default"] is True and sec["supervisor_phone_set"] is False
        assert "dev-key" not in str(sec)
        # worker with the old placeholder supervisor number follows SUPERVISOR_PHONE once it is set
        monkeypatch.setattr(settings, "supervisor_phone", "+919555566666")
        assert c.get("/api/v1/workers/W-001").json()["supervisor_phone"] == "+919555566666"
        W = worker(c)
        close_open(c, W)
        c.post("/api/v1/emergency", headers=W, json={})
        sos = [d for d in c.get("/api/v1/deliveries").json() if "SAFESEWER SOS" in d["body"]][0]
        assert sos["to"] == "+919555566666"
        assert c.get("/api/v1/config/security").json()["supervisor_phone_set"] is True
