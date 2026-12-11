import time

from fastapi.testclient import TestClient

from app import notify
from app.config import settings
from app.main import app


class FakeResp:
    status_code = 200
    text = '{"return":true}'

    def json(self):
        return {"return": True}


def test_fast2sms_path(monkeypatch):
    sent = []
    monkeypatch.setattr(settings, "sms_provider", "fast2sms")
    monkeypatch.setattr(settings, "fast2sms_api_key", "test-key")
    monkeypatch.setattr(notify.httpx, "post", lambda url, **kw: sent.append(kw["json"]) or FakeResp())
    with TestClient(app) as c:
        r = c.post("/api/v1/sms/test", json={"to": "+91 98765 43210"}).json()
        assert r["status"] == "queued"
        for _ in range(50):
            d = next(x for x in c.get("/api/v1/deliveries").json() if "test message" in x["body"])
            if d["status"] != "queued":
                break
            time.sleep(0.1)
        assert d["status"] == "sent"
        assert sent[0]["numbers"] == "9876543210" and sent[0]["route"] == "q"
