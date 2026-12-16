"""Two-node simulator. Every reading it makes is flagged simulated=true.

Scenarios (POST /api/v1/sim/scenario):
  normal      - steady low water, steady gas
  blockage    - water rises at the chosen manhole and stays (not draining);
                the upstream manhole backs up a little later; gas trend creeps up
  gas_rise    - gas trend climbs at the chosen manhole
  rain_surge  - water rises at the top of the line first, then each manhole downstream, then all drain
"""
import asyncio
import logging
import random

from .db import SessionLocal
from .ingest import GasRaw, Gps, ReadingIn, ingest
from .models import Device, Manhole
from .seed import FLOW_ORDER

log = logging.getLogger("safesewer.sim")

BASE_GAS = {"mq136": 700, "mq7": 500, "mq4": 900}  # same as the history generator
NORMAL_LEVEL = 25.0
WARMUP_TICKS = 3


class NodeState:
    def __init__(self, device_id: str, manhole_id: str, lat: float, lon: float, depth: float, seq: int,
                 upstream: str | None):
        self.device_id, self.manhole_id, self.lat, self.lon, self.depth = device_id, manhole_id, lat, lon, depth
        self.seq, self.upstream, self.ticks = seq, upstream, 0
        self.level = NORMAL_LEVEL
        self.gas_extra = {"mq136": 0.0, "mq7": 0.0, "mq4": 0.0}
        self.battery = 8.2  # 2S pack


class Simulator:
    def __init__(self):
        self.nodes: dict[str, NodeState] = {}
        self.scenario = "normal"
        self.target: str = "MH-PN-002"
        self.tick_in_scenario = 0
        self._task: asyncio.Task | None = None

    def load_nodes(self) -> None:
        with SessionLocal() as db:
            for d in db.query(Device).filter(Device.simulated.is_(True)).all():
                mh = db.get(Manhole, d.manhole_id)
                up = db.query(Manhole.id).filter(Manhole.downstream_id == mh.id).scalar()
                self.nodes[mh.id] = NodeState(d.id, mh.id, mh.lat, mh.lon, mh.depth_cm, d.last_seq or 0, up)

    def set_scenario(self, scenario: str, manhole_id: str | None) -> None:
        self.scenario = scenario
        self.target = manhole_id or "MH-PN-002"
        self.tick_in_scenario = 0

    def _step_node(self, n: NodeState) -> None:
        t, sc = self.tick_in_scenario, self.scenario
        goal_level, gas_goal = NORMAL_LEVEL, {"mq136": 0, "mq7": 0, "mq4": 0}
        rate = 2.0

        if sc == "blockage":
            if n.manhole_id == self.target:
                goal_level, gas_goal = n.depth * 0.70, {"mq136": 500, "mq7": 150, "mq4": 450}
            elif self.target in self.nodes and n.manhole_id == self.nodes[self.target].upstream and t > 8:
                goal_level = n.depth * 0.55
        elif sc == "gas_rise" and n.manhole_id == self.target:
            gas_goal = {"mq136": 900, "mq7": 400, "mq4": 800}
            rate = 2.0
        elif sc == "rain_surge":
            delay = 4 * FLOW_ORDER.index(n.manhole_id) if n.manhole_id in FLOW_ORDER else 0
            if delay <= t < delay + 12:
                goal_level, rate = n.depth * 0.75, 8.0
            elif t >= delay + 12:
                goal_level, rate = NORMAL_LEVEL, 3.0  # drains back (recovery)

        # move level toward goal; once at goal it stays nearly flat (stagnant)
        diff = goal_level - n.level
        n.level += max(-rate, min(rate, diff))
        n.level += random.uniform(-0.3, 0.3)
        for g in n.gas_extra:
            gd = gas_goal[g] - n.gas_extra[g]
            n.gas_extra[g] += max(-60, min(60, gd))
        n.battery = max(6.6, n.battery - 0.001)

    def make_reading(self, n: NodeState) -> ReadingIn:
        n.seq += 1
        n.ticks += 1
        gas = {g: int(min(4095, BASE_GAS[g] + n.gas_extra[g] + random.gauss(0, 15))) for g in BASE_GAS}
        return ReadingIn(
            device_id=n.device_id, seq=n.seq, simulated=True, fw="sim-0.1",
            gas_raw=GasRaw(**gas), gas_warm=n.ticks > WARMUP_TICKS,
            water_distance_cm=round(n.depth - max(0.0, n.level), 1),
            temp_c=round(27 + random.uniform(-0.5, 0.5), 1), rh_pct=round(82 + random.uniform(-2, 2), 1),
            gps=Gps(lat=n.lat, lon=n.lon, fix=True), battery_v=round(n.battery, 2),
            rssi_dbm=random.randint(-75, -60), uptime_s=n.ticks * 5,
        )

    def tick(self) -> None:
        with SessionLocal() as db:
            real = {d.manhole_id for d in db.query(Device).filter(Device.simulated.is_(False)).all()}
            for n in self.nodes.values():
                if n.manhole_id in real:
                    continue  # a real node reports here now
                self._step_node(n)
                try:
                    ingest(db, self.make_reading(n))
                except Exception:  # keep the demo running
                    log.exception("sim ingest failed")
                    db.rollback()
        self.tick_in_scenario += 1

    async def run(self, interval_s: float) -> None:
        self.load_nodes()
        log.warning("Simulator running for %s every %.1fs (all readings flagged simulated)",
                    list(self.nodes), interval_s)
        while True:
            await asyncio.to_thread(self.tick)
            await asyncio.sleep(interval_s)


sim = Simulator()
