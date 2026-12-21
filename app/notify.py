"""SMS sending through an SMS service from the server (team decision, 11 Dec).

SMS_PROVIDER=console  -> only logs + records in /deliveries (nothing is sent)
SMS_PROVIDER=android  -> FREE: "SMS Gateway for Android" app on a team phone sends from its own SIM
                         (SMS_GATEWAY_URL / SMS_GATEWAY_USER / SMS_GATEWAY_PASS)
SMS_PROVIDER=fast2sms -> paid Fast2SMS "Quick SMS" route, key in FAST2SMS_API_KEY

The HTTP call runs in a background thread, so a slow or failed SMS never delays
sensor ingestion. Every attempt is recorded in alert_deliveries.
"""
import logging
from concurrent.futures import ThreadPoolExecutor

import httpx
from sqlalchemy.orm import Session

from .config import settings
from .models import AlertDelivery

log = logging.getLogger("safesewer.notify")
_pool = ThreadPoolExecutor(max_workers=2, thread_name_prefix="sms")


def _post(to: str, body: str) -> tuple[bool, str]:
    digits = "".join(c for c in to if c.isdigit())
    if settings.sms_provider == "android":
        r = httpx.post(settings.sms_gateway_url, auth=(settings.sms_gateway_user, settings.sms_gateway_pass),
                       json={"textMessage": {"text": body}, "phoneNumbers": ["+91" + digits[-10:]]}, timeout=15)
        return 200 <= r.status_code < 300, r.text[:500]
    r = httpx.post("https://www.fast2sms.com/dev/bulkV2", headers={"authorization": settings.fast2sms_api_key},
                   json={"route": "q", "message": body, "numbers": digits[-10:], "flash": 0}, timeout=15)
    return r.status_code == 200 and r.json().get("return") is True, r.text[:500]


def _provider_ready() -> bool:
    if settings.sms_provider == "android":
        return bool(settings.sms_gateway_url)
    if settings.sms_provider == "fast2sms":
        return bool(settings.fast2sms_api_key)
    return False


def _send(delivery_id: int, to: str, body: str) -> None:
    from .db import SessionLocal
    status, error = "failed", None
    try:
        ok, text = _post(to, body)
        status, error = ("sent", None) if ok else ("failed", text)
    except Exception as e:  # network, JSON, anything: record it, never crash
        error = str(e)[:500]
    if status == "failed":
        log.error("SMS to %s failed: %s", to, error)
    with SessionLocal() as db:
        d = db.get(AlertDelivery, delivery_id)
        if d:
            d.status, d.error = status, error
            db.commit()


def is_blocked(to: str) -> bool:
    digits = "".join(c for c in (to or "") if c.isdigit())
    blocked = [b.strip() for b in settings.sms_blocked_numbers.split(",") if b.strip()]
    return not digits or any(digits[-10:] == b[-10:] for b in blocked)


def send_sms(db: Session, to: str, body: str, alert_pk: int | None = None) -> AlertDelivery:
    blocked = is_blocked(to)
    real = _provider_ready() and not blocked
    d = AlertDelivery(alert_pk=alert_pk, channel="sms", to=to, body=body,
                      status="queued" if real else ("blocked_demo_number" if blocked else "logged_only"))
    db.add(d)
    db.flush()
    if real:
        # send after the surrounding transaction commits, so the row exists for the worker thread
        from sqlalchemy import event
        delivery_id = d.id

        @event.listens_for(db, "after_commit", once=True)
        def _go(_session):
            _pool.submit(_send, delivery_id, to, body)
    else:
        log.warning("[SMS console] to=%s body=%s", to, body)
    return d


DEFAULT_DEVICE_KEYS = "SS-PN-001:dev-key-001,SS-PN-002:dev-key-002"


def supervisor_phones(w) -> set[str]:
    """Where a worker's supervisor alerts go, worked out at send time: always SUPERVISOR_PHONE, plus the
    worker's own supervisor number if it is a real one (not empty, not a blocked demo/placeholder number)."""
    phones = {settings.supervisor_phone}
    own = (getattr(w, "supervisor_phone", None) or "").strip()
    if own and not is_blocked(own):
        phones.add(own)
    return phones
