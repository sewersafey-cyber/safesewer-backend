"""Base records for the two real nodes. No sensor data and no made-up coordinates:
a manhole's location comes from its node's GPS fix (or an admin sets it with PATCH /manholes/{id})."""
from sqlalchemy.orm import Session

from .auth import hash_pin
from .config import settings
from .models import Device, Manhole, Task, Worker

NODES = [
    # manhole, device, name, downstream
    ("MH-PN-001", "SS-PN-001", "Manhole 1 (NODE_1)", "MH-PN-002"),
    ("MH-PN-002", "SS-PN-002", "Manhole 2 (NODE_2)", None),
]
REAL_MANHOLES = [n[0] for n in NODES]


def seed(db: Session) -> None:
    if db.get(Manhole, "MH-PN-001"):
        return
    for mid, _, name, down in NODES:
        db.add(Manhole(id=mid, name=name, area="", lat=None, lon=None, depth_cm=150, downstream_id=down))
    db.flush()
    for mid, did, _, _ in NODES:
        db.add(Device(id=did, manhole_id=mid, simulated=False))
    # Demo login for the cleaner app: phone 9876543210, PIN 1234
    db.add(Worker(id="W-001", name="Demo Worker", phone="+919876543210", lang="mr",
                  supervisor_phone=settings.supervisor_phone, pin_hash=hash_pin("1234")))
    db.flush()
    db.add(Task(id="TK-0001", manhole_id="MH-PN-002", worker_id="W-001", type="inspection",
                title_key="task.inspection", assigned_by="supervisor", note="Demo task"))
    db.commit()
