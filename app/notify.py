"""SMS sending through an SMS service from the server (team decision, 11 Dec).

SMS_PROVIDER=console  -> only logs + records in /deliveries (nothing is sent)
SMS_PROVIDER=fast2sms -> Fast2SMS "Quick SMS" route (no DLT template needed), key in FAST2SMS_API_KEY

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


def _send_fast2sms(delivery_id: int, to: str, body: str) -> None:
    from .db import SessionLocal
    status, error = "failed", None
    try:
        r = httpx.post(
            "https://www.fast2sms.com/dev/bulkV2",
            headers={"authorization": settings.fast2sms_api_key},
            json={"route": "q", "message": body, "numbers": "".join(c for c in to if c.isdigit())[-10:],
                  "flash": 0},
            timeout=15,
        )
        ok = r.status_code == 200 and r.json().get("return") is True
        status, error = ("sent", None) if ok else ("failed", r.text[:500])
    except Exception as e:  # network, JSON, anything: record it, never crash
        error = str(e)[:500]
    if status == "failed":
        log.error("SMS to %s failed: %s", to, error)
    with SessionLocal() as db:
        d = db.get(AlertDelivery, delivery_id)
        if d:
            d.status, d.error = status, error
            db.commit()


def send_sms(db: Session, to: str, body: str, alert_pk: int | None = None) -> AlertDelivery:
    real = settings.sms_provider == "fast2sms" and bool(settings.fast2sms_api_key)
    d = AlertDelivery(alert_pk=alert_pk, channel="sms", to=to, body=body,
                      status="queued" if real else "logged_only")
    db.add(d)
    db.flush()
    if real:
        # send after the surrounding transaction commits, so the row exists for the worker thread
        from sqlalchemy import event
        delivery_id = d.id

        @event.listens_for(db, "after_commit", once=True)
        def _go(_session):
            _pool.submit(_send_fast2sms, delivery_id, to, body)
    else:
        log.warning("[SMS console] to=%s body=%s", to, body)
    return d
