"""Cleaner site visits: overdue watch and plain SMS to cleaners who are on site.

SMS wording rules: short, capitals, never says it is OK to go down.
"""
from datetime import datetime, timedelta, timezone

from sqlalchemy import select
from sqlalchemy.orm import Session

from . import config as C
from .models import Alert, Manhole, SiteVisit, Worker, utcnow
from .notify import send_sms

OPEN = ("on_site", "overdue")
IST = timezone(timedelta(hours=5, minutes=30))

# What a cleaner reads. Kept to a few plain words on purpose.
PLAIN = {
    "gas_rise": "GAS HIGH",
    "gas_sensor_saturated": "GAS HIGH",
    "gas_and_stagnant": "GAS HIGH AND WATER NOT DRAINING",
    "water_rise": "WATER RISING",
    "water_stagnant": "WATER NOT DRAINING",
    "device_offline": "SENSOR NOT REPORTING",
}


def ist_hm(dt: datetime) -> str:
    return dt.replace(tzinfo=timezone.utc).astimezone(IST).strftime("%I:%M %p")


def open_visits(db: Session, manhole_id: str) -> list[SiteVisit]:
    return list(db.scalars(select(SiteVisit).where(SiteVisit.manhole_id == manhole_id,
                                                   SiteVisit.status.in_(OPEN))).all())


def cleaner_alert_text(a: Alert) -> str:
    what = PLAIN.get(a.type, a.type.replace("_", " ").upper())
    head = f"\u26a0 SAFESEWER {a.level.upper()} - {a.manhole_id}: {what}."
    if a.type == "device_offline":
        return f"{head} IF INSIDE, COME OUT. CALL SUPERVISOR."
    return f"{head} IF INSIDE, COME OUT NOW. DO NOT GO DOWN. CALL SUPERVISOR."


def cleaner_clear_text(manhole_id: str) -> str:
    return f"SAFESEWER - {manhole_id}: READINGS BACK TO NORMAL. ASK YOUR SUPERVISOR BEFORE GOING DOWN."


def on_site_phones(db: Session, manhole_id: str) -> set[str]:
    ids = {v.worker_id for v in open_visits(db, manhole_id)}
    return {w.phone for w in db.scalars(select(Worker).where(Worker.id.in_(ids))).all()} if ids else set()


def has_open_warning(db: Session, manhole_id: str) -> bool:
    return db.scalar(select(Alert.pk).where(Alert.manhole_id == manhole_id, Alert.status != "closed",
                                            Alert.level.in_(("warning", "danger")),
                                            Alert.type != "worker_overdue").limit(1)) is not None


def all_clear_if_needed(db: Session, manhole_id: str, closed_any: bool) -> None:
    """After alerts closed: if nothing is left open there, tell the cleaners on site (not permission to enter)."""
    if not closed_any:
        return
    db.flush()
    if has_open_warning(db, manhole_id):
        return
    for p in on_site_phones(db, manhole_id):
        send_sms(db, p, cleaner_clear_text(manhole_id))


def check_overdue(db: Session) -> None:
    now = utcnow()
    late = db.scalars(select(SiteVisit).where(SiteVisit.status == "on_site", SiteVisit.expected_out_at < now)).all()
    for v in late:
        w = db.get(Worker, v.worker_id)
        mh = db.get(Manhole, v.manhole_id)
        v.status = "overdue"
        name = w.name if w else v.worker_id
        a = Alert(manhole_id=v.manhole_id, type="worker_overdue", level="danger", sensor=None,
                  detail=f"{name} ({v.worker_id}) checked in {ist_hm(v.checkin_at)} IST, "
                         f"expected out by {ist_hm(v.expected_out_at)} IST, no check-out yet",
                  created_at=now)
        db.add(a)
        db.flush()
        v.overdue_alert_pk = a.pk
        phone = w.phone if w else "?"
        body = (f"\u26a0 SAFESEWER DANGER - CLEANER NOT OUT: {name.upper()} ({v.worker_id}, {phone}) AT "
                f"{v.manhole_id} SINCE {ist_hm(v.checkin_at)}. CALL NOW.")
        sup = {C.settings.supervisor_phone} | ({w.supervisor_phone} if w and w.supervisor_phone else set())
        for p in sup:
            send_sms(db, p, body, alert_pk=a.pk)
    db.commit()


def close_overdue_alert(db: Session, v: SiteVisit) -> None:
    if v.overdue_alert_pk and (a := db.get(Alert, v.overdue_alert_pk)) and a.status != "closed":
        a.status, a.closed_at = "closed", utcnow()
