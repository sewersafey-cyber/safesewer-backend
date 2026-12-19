"""Runs the DRP/SHI module (vendored safesewer_analytics) inside the backend on a timer,
so the website and app always have fresh scores. Results are stored exactly like
POST /manholes/{id}/scores, so an external run of the module works the same way."""
import logging
from datetime import timedelta, timezone

from sqlalchemy import delete, select
from sqlalchemy.orm import Session

from safesewer_analytics.scores import compute_scores

from .config import settings
from .models import AuditLog, Manhole, Reading, Score, utcnow

log = logging.getLogger("safesewer.scoring")


def points_for(db: Session, mh_id: str, days: int = 14):
    since = utcnow() - timedelta(days=days)
    rows = db.execute(select(Reading.ts, Reading.water_level_cm, Reading.simulated)
                      .where(Reading.manhole_id == mh_id, Reading.ts >= since).order_by(Reading.ts)).all()
    pts = [(r.ts.replace(tzinfo=timezone.utc), r.water_level_cm) for r in rows]
    return pts, any(r.simulated for r in rows)


def score_all(db: Session) -> None:
    now = utcnow().replace(tzinfo=timezone.utc)
    for mh in db.scalars(select(Manhole)).all():
        try:
            pts, simulated = points_for(db, mh.id)
            prev = db.scalar(select(Score).where(Score.manhole_id == mh.id).order_by(Score.id.desc()).limit(1))
            shi_prev = (prev.payload or {}).get("shi") if prev and isinstance(prev.payload, dict) else None
            prev_shi = shi_prev.get("score") if isinstance(shi_prev, dict) else None
            payload = compute_scores(mh.id, pts, now, simulated, previous_shi=prev_shi)
            db.add(Score(manhole_id=mh.id, payload=payload))
        except Exception:
            log.exception("scoring failed for %s", mh.id)
    db.flush()
    for mh in db.scalars(select(Manhole)).all():
        keep = select(Score.id).where(Score.manhole_id == mh.id).order_by(Score.id.desc()).limit(settings.scores_keep)
        db.execute(delete(Score).where(Score.manhole_id == mh.id, Score.id.not_in(keep)))
    db.add(AuditLog(actor="drp_shi_module", action="scores_computed", target="all", detail={}))
    db.commit()
