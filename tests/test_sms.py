import time

from fastapi.testclient import TestClient

from app import notify
from app.config import settings
from app.main import app
from test_api import admin_login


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
        admin_login(c)
        r = c.post("/api/v1/sms/test", json={"to": "+91 98765 43210"}).json()
        assert r["status"] == "queued"
        for _ in range(50):
            d = next(x for x in c.get("/api/v1/deliveries").json() if "test message" in x["body"])
            if d["status"] != "queued":
                break
            time.sleep(0.1)
        assert d["status"] == "sent"
        assert sent[0]["numbers"] == "9876543210" and sent[0]["route"] == "q"


def test_android_gateway_path(monkeypatch):
    sent = []

    class R:
        status_code = 202
        text = '{"id":"x","state":"Pending"}'

    monkeypatch.setattr(settings, "sms_provider", "android")
    monkeypatch.setattr(settings, "sms_gateway_url", "http://192.168.1.50:8080/message")
    monkeypatch.setattr(notify.httpx, "post", lambda url, **kw: sent.append((url, kw)) or R())
    with TestClient(app) as c:
        admin_login(c)
        assert c.post("/api/v1/sms/test", json={"to": "9876543210"}).json()["status"] == "queued"
        for _ in range(50):
            d = next(x for x in c.get("/api/v1/deliveries").json() if "test message" in x["body"] and x["to"] == "9876543210")
            if d["status"] != "queued":
                break
            time.sleep(0.1)
        assert d["status"] == "sent"
        url, kw = sent[0]
        assert kw["json"]["phoneNumbers"] == ["+919876543210"] and "text" in kw["json"]["textMessage"]
