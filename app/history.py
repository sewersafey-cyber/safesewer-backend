"""Backfill SIMULATED history so DRP/SHI have something to learn from on a fresh start.

Uses the DRP/SHI team's generator (safesewer_analytics.simulate) for MH-PN-001/002.
MH-PN-003 and MH-PN-004 reuse those series shifted 10 min earlier/later (also simulated).
History goes straight into the readings table: no alert rules run on it.
"""
import logging
import time
from datetime import datetime, timedelta, timezone

from sqlalchemy import insert, select
from sqlalchemy.orm import Session

from safesewer_analytics.simulate import generate

from .models import Manhole, Reading

log = logging.getLogger("safesewer.history")


def _row(r: dict, mh_id: str, dev_id: str, shift: timedelta) -> dict:
    ts = datetime.strptime(r["ts"], "%Y-%m-%dT%H:%M:%SZ") + shift
    g = r["gas_raw"]
    return dict(device_id=dev_id, manhole_id=mh_id, seq=0, ts=ts, ts_from_server=False, simulated=True,
                mq136=g["mq136"], mq7=g["mq7"], mq4=g["mq4"], gas_warm=True,
                water_distance_cm=r["water_distance_cm"], water_level_cm=r["water_level_cm"],
                temp_c=r["temp_c"], rh_pct=r["rh_pct"], lat=None, lon=None,
                battery_v=round(r["battery_v"] * 2, 2),  # generator gives 1-cell volts; packs are 2S
                rssi_dbm=r["rssi_dbm"])


COLS = ["device_id", "manhole_id", "seq", "ts", "ts_from_server", "simulated", "mq136", "mq7", "mq4", "gas_warm",
        "water_distance_cm", "water_level_cm", "temp_c", "rh_pct", "lat", "lon", "battery_v", "rssi_dbm"]


def _copy_pg(db: Session, rows: list[dict]) -> None:
    cur = db.connection().connection.driver_connection.cursor()
    with cur.copy(f"COPY sensor_readings ({', '.join(COLS)}) FROM STDIN") as cp:
        for r in rows:
            cp.write_row([r[c] for c in COLS])


def backfill(db: Session, days: int, scenario: str = "normal") -> int:
    if days <= 0 or db.scalar(select(Reading.id).where(Reading.seq == 0).limit(1)) is not None:
        return 0  # off, or history already loaded (history rows have seq 0)
    t0 = time.monotonic()
    log.warning("Loading %d days of SIMULATED history in the background...", days)
    end = datetime.now(timezone.utc) - timedelta(seconds=30)
    data = generate(scenario, end=end, days=days)["readings"]
    plan = [("MH-PN-001", "MH-PN-001", timedelta(0)), ("MH-PN-002", "MH-PN-002", timedelta(0)),
            ("MH-PN-003", "MH-PN-001", timedelta(minutes=-10)), ("MH-PN-004", "MH-PN-002", timedelta(minutes=10))]
    total = 0
    for mh_id, src, shift in plan:
        if not db.get(Manhole, mh_id):
            continue
        rows = [_row(r, mh_id, mh_id.replace("MH", "SS"), shift) for r in data[src]]
        rows = [r for r in rows if r["ts"] <= end.replace(tzinfo=None)]
        if db.bind.dialect.name == "postgresql":
            _copy_pg(db, rows)  # COPY: one stream instead of thousands of INSERTs (fast over the internet)
        else:
            for i in range(0, len(rows), 5000):
                db.execute(insert(Reading), rows[i:i + 5000])
        total += len(rows)
    db.commit()
    log.warning("Backfilled %d SIMULATED history readings (%d days, scenario=%s) in %.1f s",
                total, days, scenario, time.monotonic() - t0)
    return total
