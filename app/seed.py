"""Demo data: 2 manholes, 2 devices (simulated), 1 worker, 1 task. Pune placeholders."""
from sqlalchemy.orm import Session

from .config import settings
from .models import Device, Manhole, Task, Worker


def seed(db: Session) -> None:
    if db.get(Manhole, "MH-PN-001"):
        return
    db.add_all([
        # Placeholder coordinates near Shivajinagar, Pune. Replace with real ones.
        Manhole(id="MH-PN-001", name="Manhole 1 (upstream)", lat=18.5308, lon=73.8474, depth_cm=150,
                downstream_id="MH-PN-002"),
        Manhole(id="MH-PN-002", name="Manhole 2 (downstream)", lat=18.5296, lon=73.8489, depth_cm=150),
    ])
    db.flush()
    db.add_all([
        Device(id="SS-PN-001", manhole_id="MH-PN-001", simulated=settings.sim_enabled),
        Device(id="SS-PN-002", manhole_id="MH-PN-002", simulated=settings.sim_enabled),
        Worker(id="W-001", name="Demo Worker", phone="+910000000001", lang="mr",
               supervisor_phone=settings.supervisor_phone),
    ])
    db.flush()
    db.add(Task(id="TK-0001", manhole_id="MH-PN-002", worker_id="W-001", type="inspection",
                title_key="task.inspection", assigned_by="supervisor", note="Demo task"))
    db.commit()
