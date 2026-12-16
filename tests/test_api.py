from datetime import datetime, timedelta, timezone

from fastapi.testclient import TestClient

from app.main import app

KEY = {"X-Device-Key": "dev-key-001"}
T0 = datetime(2030, 1, 1, 10, 0, tzinfo=timezone.utc)  # after the backfilled history


def admin_login(c):
    r = c.post("/api/v1/auth/admin/login", json={"username": "admin", "password": "test-admin-pw"})
    assert r.status_code == 200, r.text
    c.headers["Authorization"] = f"Bearer {r.json()['token']}"


def reading(seq, minutes, mq136=600, mq4=900, dist=125.0, warm=True, dev="SS-PN-001"):
    return {"device_id": dev, "seq": seq, "ts": (T0 + timedelta(minutes=minutes)).isoformat(),
            "gas_raw": {"mq136": mq136, "mq7": 480, "mq4": mq4}, "gas_warm": warm,
            "water_distance_cm": dist, "battery_v": 8.0}


def test_history_and_scores():
    from app.history import backfill
    from app.db import SessionLocal
    from app.scoring import score_all
    with TestClient(app) as c:
        admin_login(c)
        with SessionLocal() as db:
            n = backfill(db, 3)
            assert n > 4 * 3 * 2800
            score_all(db)
        wl = c.get("/api/v1/manholes/MH-PN-002/water-level").json()
        assert wl["simulated"] is True and len(wl["points"]) > 3 * 2800
        m = c.get("/api/v1/manholes/MH-PN-002").json()
        assert m["scores"]["manhole_id"] == "MH-PN-002" and "shi" in m["scores"]
        assert m["upstream"] == ["MH-PN-001"] and m["downstream"] == ["MH-PN-004"]
        assert c.get("/api/v1/alerts?status=open").json() == []  # history never triggers alerts


def test_device_key_required():
    with TestClient(app) as c:
        # SS-PN-003 exists but has no configured key, so it must be rejected whatever is sent
        for headers in ({}, {"X-Device-Key": ""}, {"X-Device-Key": "wrong"}, KEY):
            r = c.post("/api/v1/readings", json=reading(1, 0, dev="SS-PN-003"), headers=headers)
            assert r.status_code == 401
        assert c.post("/api/v1/readings", json=reading(1, 0), headers={"X-Device-Key": "wrong"}).status_code == 401


def test_flow():
    with TestClient(app) as c:
        assert c.get("/api/v1/manholes").status_code == 401
        assert c.post("/api/v1/auth/admin/login", json={"username": "admin", "password": "nope"}).status_code == 401
        admin_login(c)
        assert c.post("/api/v1/readings", json=reading(1, 0)).status_code == 401
        for i in range(1, 11):  # baseline
            assert c.post("/api/v1/readings", json=reading(i, i * 0.5), headers=KEY).status_code == 200
        # duplicate seq is ignored
        assert c.post("/api/v1/readings", json=reading(10, 5), headers=KEY).json()["duplicate"] is True

        # gas rise of +800 -> danger
        r = c.post("/api/v1/readings", json=reading(11, 6, mq136=1400), headers=KEY).json()
        types = {(a["type"], a["level"]) for a in r["alerts"]}
        assert ("gas_rise", "danger") in types

        # water high (distance 25 cm of 150 -> level 125 = 83%) and flat for > 2 min -> stagnant + combined
        for i, m in enumerate(range(7, 12)):
            c.post("/api/v1/readings", json=reading(12 + i, m, mq136=1400, dist=25.0), headers=KEY)
        open_types = {a["type"] for a in c.get("/api/v1/alerts?status=open").json()}
        assert {"gas_rise", "water_rise", "water_stagnant", "gas_and_stagnant"} <= open_types

        a = c.get("/api/v1/alerts?status=open").json()[0]
        assert a["message_key"].startswith("alert.") and "Do not enter" in a["safety"]
        acked = c.post(f"/api/v1/alerts/{a['id']}/ack", json={"by": "someone-else"}).json()
        assert acked["status"] == "acknowledged" and acked["acknowledged_by"] == "U-001"
        # acknowledging never clears the manhole status; only the condition clearing does
        assert c.get("/api/v1/manholes/MH-PN-001").json()["status"] == "danger"
        assert [x["id"] for x in c.get("/api/v1/alerts?status=acknowledged").json()] == [a["id"]]
        assert a["id"] in [x["id"] for x in c.get("/api/v1/alerts?status=open").json()]

        wl = c.get("/api/v1/manholes/MH-PN-001/water-level",
                   params={"from": T0.isoformat(), "to": (T0 + timedelta(hours=1)).isoformat()}).json()
        assert wl["points"][-1]["level_cm"] == 125.0

        assert c.post("/api/v1/manholes/MH-PN-001/scores", json={"drp": {"x": 1}, "shi": 70}).status_code == 200
        assert c.get("/api/v1/manholes/MH-PN-001/scores").json()["shi"] == 70

        assert c.get("/api/v1/tasks?worker_id=W-001").json()[0]["id"] == "TK-0001"
        assert c.post("/api/v1/tasks/TK-0001/accept").json()["status"] == "accepted"
        ci = c.post("/api/v1/checkins", json={"worker_id": "W-001", "manhole_id": "MH-PN-001",
                                              "task_id": "TK-0001"}).json()
        assert "not permission to enter" in ci["note"]
        assert c.post("/api/v1/emergency", json={"worker_id": "W-001"}).json()["sms_status"] == "logged_only"

        assert c.get("/api/v1/methane/events").json()["events"] == []
        assert c.get("/api/v1/suggestions", params={"manhole_id": "MH-PN-001"}).json()["suggestions"]
        assert c.get("/api/v1/devices").json()[0]["id"] == "SS-PN-001"
        assert len(c.get("/api/v1/audit").json()) >= 4
        assert c.get("/api/v1/export.csv", params={"hours": 100000}).text.count("\n") > 10
        assert c.get("/api/v1/report.pdf").content[:4] == b"%PDF"
        cmp_ = c.get("/api/v1/compare", params={"manhole_id": "MH-PN-001",
                                                "at": (T0 + timedelta(minutes=6)).isoformat()}).json()
        assert cmp_["before"]["readings"] > 0 and cmp_["after"]["readings"] > 0
        assert len(c.get("/api/v1/manholes").json()) == 4
        assert c.get("/api/v1/manholes/MH-PN-001/readings").json()["manhole_id"] == "MH-PN-001"
        iv = lambda a, b: f"{(T0 + timedelta(minutes=a)).isoformat()}/{(T0 + timedelta(minutes=b)).isoformat()}"
        cmp2 = c.get("/api/v1/compare", params={"manhole_id": "MH-PN-001", "before": iv(0, 6),
                                                "after": iv(6, 12)}).json()
        assert cmp2["after"]["water_level_peak_cm"] == 125.0
        assert c.get("/api/v1/workers").json()[0]["id"] == "W-001"
        assert c.post("/api/v1/auth/login", json={"phone": "9876543210", "pin": "0000"}).status_code == 401
        lg = c.post("/api/v1/auth/login", json={"phone": "98765 43210", "pin": "1234"}).json()
        assert lg["worker"]["id"] == "W-001"
        W = {"Authorization": f"Bearer {lg['token']}"}
        assert c.get("/api/v1/auth/me", headers=W).json()["id"] == "W-001"
        assert c.get("/api/v1/auth/me").json()["user"]["role"] == "admin"
        assert c.get("/api/v1/auth/me", headers={"Authorization": "Bearer x.y"}).status_code == 401
        # worker permissions
        assert c.get("/api/v1/audit", headers=W).status_code == 403
        assert c.post("/api/v1/tasks", headers=W, json={"manhole_id": "MH-PN-001", "worker_id": "W-001",
                                                        "type": "cleaning"}).status_code == 403
        assert c.get("/api/v1/workers/W-002", headers=W).status_code == 403
        assert all(t["worker_id"] == "W-001" for t in c.get("/api/v1/tasks?worker_id=X", headers=W).json())
        mw = c.get("/api/v1/manholes", headers=W).json()
        assert len(mw) == 4 and all(m["scores"] is None and m["shi_score"] is None for m in mw)
        # W-001 is assigned only MH-PN-002 (TK-0001); alert on MH-PN-001 cannot be acked by the worker
        a1 = c.get("/api/v1/alerts?status=open&manhole_id=MH-PN-001", headers=W).json()[0]
        assert c.post(f"/api/v1/alerts/{a1['id']}/ack", headers=W, json={}).status_code == 403
        audit_rows = c.get("/api/v1/audit").json()
        assert any(r["actor"] == "U-001" and r["action"] == "alert_ack" for r in audit_rows)
        assert c.post("/api/v1/emergencies/1/resolve").json()["status"] == "resolved"
        assert c.get("/api/v1/tasks", params={"manhole_id": "MH-PN-002"}).json()[0]["id"] == "TK-0001"
        assert c.post("/api/v1/audit", json={"action": "export_pdf", "detail": {"action": "x"}}).json()["ok"]
        fc = c.get("/api/v1/network/first-change").json()
        assert {"from": "MH-PN-001", "to": "MH-PN-002"} in fc["links"]
        assert c.get("/api/v1/config/limits").json()["gas_rise_above_baseline_raw"]["mq4"]["danger"] == 700
