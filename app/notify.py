"""SMS / push sending. Default provider 'console' only logs, so nothing is sent
until the team picks a real SMS provider and sets SMS_PROVIDER + key."""
import logging

import httpx
from sqlalchemy.orm import Session

from .config import settings
from .models import AlertDelivery

log = logging.getLogger("safesewer.notify")


def send_sms(db: Session, to: str, body: str, alert_pk: int | None = None) -> AlertDelivery:
    status, error = "logged_only", None
    if settings.sms_provider == "fast2sms" and settings.fast2sms_api_key:
        try:
            r = httpx.post(
                "https://www.fast2sms.com/dev/bulkV2",
                headers={"authorization": settings.fast2sms_api_key},
                json={"route": "q", "message": body, "numbers": to.replace("+91", "")},
                timeout=10,
            )
            status = "sent" if r.status_code == 200 else "failed"
            if status == "failed":
                error = r.text[:500]
        except httpx.HTTPError as e:
            status, error = "failed", str(e)
    else:
        log.warning("[SMS console] to=%s body=%s", to, body)
    d = AlertDelivery(alert_pk=alert_pk, channel="sms", to=to, body=body, status=status, error=error)
    db.add(d)
    return d
