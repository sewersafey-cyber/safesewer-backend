"""Demo data: 4 manholes in a line (003 -> 001 -> 002 -> 004), all SIMULATED devices,
1 worker, 1 task. Coordinates are placeholders near Shivajinagar, Pune."""
from sqlalchemy.orm import Session

from .config import settings
from .auth import hash_pin
from .models import Device, Manhole, Task, Worker

MANHOLES = [
    # id, name, area, lat, lon, downstream
    ("MH-PN-003", "Manhole 3 (top of line)", "Shivajinagar", 18.5320, 73.8460, "MH-PN-001"),
    ("MH-PN-001", "Manhole 1 (upstream)", "Shivajinagar", 18.5308, 73.8474, "MH-PN-002"),
    ("MH-PN-002", "Manhole 2 (downstream)", "Shivajinagar", 18.5296, 73.8489, "MH-PN-004"),
    ("MH-PN-004", "Manhole 4 (end of line)", "Shivajinagar", 18.5285, 73.8503, None),
]
# Order along the flow, used by the simulator for delays
FLOW_ORDER = [m[0] for m in MANHOLES]


def seed(db: Session) -> None:
    if db.get(Manhole, "MH-PN-001"):
        return
    for mid, name, area, lat, lon, down in MANHOLES:
        db.add(Manhole(id=mid, name=name, area=area, lat=lat, lon=lon, depth_cm=150, downstream_id=down))
    db.flush()
    for mid, *_ in MANHOLES:
        db.add(Device(id=mid.replace("MH", "SS"), manhole_id=mid, simulated=settings.sim_enabled))
    # Demo login: phone 9876543210, PIN 1234
    db.add(Worker(id="W-001", name="Demo Worker", phone="+919876543210", lang="mr",
                  supervisor_phone=settings.supervisor_phone, pin_hash=hash_pin("1234")))
    db.flush()
    db.add(Task(id="TK-0001", manhole_id="MH-PN-002", worker_id="W-001", type="inspection",
                title_key="task.inspection", assigned_by="supervisor", note="Demo task"))
    db.commit()
