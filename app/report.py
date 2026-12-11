import io

from reportlab.lib import colors
from reportlab.lib.pagesizes import A4
from reportlab.lib.styles import getSampleStyleSheet
from reportlab.platypus import Paragraph, SimpleDocTemplate, Spacer, Table, TableStyle
from sqlalchemy import select
from sqlalchemy.orm import Session

from .analytics import iso
from .config import SAFETY_FOOTER
from .models import Alert, utcnow


def build_pdf(db: Session, manholes: list[dict]) -> bytes:
    buf = io.BytesIO()
    ss = getSampleStyleSheet()
    doc = SimpleDocTemplate(buf, pagesize=A4, title="SafeSewer report")
    parts = [Paragraph("SafeSewer status report", ss["Title"]),
             Paragraph(f"Generated {iso(utcnow())}", ss["Normal"]), Spacer(1, 8)]
    if any(m["simulated"] for m in manholes):
        parts.append(Paragraph("<b>Contains SIMULATED data.</b>", ss["Normal"]))
    parts.append(Paragraph("Gas values are raw sensor trends (ADC counts), not ppm.", ss["Normal"]))
    parts.append(Spacer(1, 10))

    rows = [["Manhole", "Status", "Water (cm)", "MQ-136", "MQ-7", "MQ-4", "Battery V", "Simulated"]]
    for m in manholes:
        l = m["latest"] or {}
        g = l.get("gas_raw") or {}
        rows.append([m["id"], m["status"], l.get("water_level_cm"), g.get("mq136"), g.get("mq7"), g.get("mq4"),
                     l.get("battery_v"), "yes" if m["simulated"] else "no"])
    t = Table([[("" if c is None else str(round(c, 1) if isinstance(c, float) else c)) for c in r] for r in rows])
    t.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                           ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey)]))
    parts += [t, Spacer(1, 12), Paragraph("Open alerts", ss["Heading2"])]

    alerts = db.scalars(select(Alert).where(Alert.status != "closed").order_by(Alert.pk.desc())).all()
    arows = [["Time (UTC)", "Manhole", "Type", "Level", "Status"]] + [
        [iso(a.created_at), a.manhole_id, a.type, a.level, a.status] for a in alerts]
    at = Table(arows)
    at.setStyle(TableStyle([("GRID", (0, 0), (-1, -1), 0.5, colors.grey),
                            ("BACKGROUND", (0, 0), (-1, 0), colors.lightgrey)]))
    parts += [at if alerts else Paragraph("None", ss["Normal"]), Spacer(1, 12),
              Paragraph(SAFETY_FOOTER, ss["Normal"])]
    doc.build(parts)
    return buf.getvalue()
