"""Simulation (component 17, mode A): builds the warehouse, all agents, and steps time.

    sim = Simulation(seed=7)                                     # fresh seeded database in a temp dir
    sim.submit_order("ORD-1024", [("SKU-101", 2), ("SKU-205", 1), ("SKU-310", 3)], "HIGH")
    sim.run_until(lambda: sim.order_status("ORD-1024") == "READY_FOR_DISPATCH")
    sim.command("MAKE_UNAVAILABLE", worker_id="W1")              # fault injection
    print(sim.kpis())

controller = BIOHIVE | B1_GREEDY | B2_OPTIMIZER | B3_NO_COOP (spec §9/22).
Default database: in-memory SQLite (db_path="file.db" keeps an SQLite file).
db_url="postgresql://..." runs the same simulation on PostgreSQL instead.
mqtt={"host": "localhost", "port": 1883} sends every message through a real MQTT 5 broker.
Tick order: clock -> bus delivers due messages -> every agent steps -> bus delivers -> invariants.
"""
from __future__ import annotations

import json
import random
from typing import Callable, Iterable, Optional

from biohive_contracts import Config, Controller, Event, Priority, ZoneId
from biohive_contracts.enums import SafetyScope
from biohive_contracts.models import DecisionRecord, SafetyCommand, SimCommand

import seed as seedmod
from biohive_core.db import Db

from .baselines import CentralController
from .bus import InMemoryBus
from .clock import SimClock
from .invariants import InvariantMonitor
from .learning import ChangeRegistry, EstimatorStore
from .resource_agent import ResourceAgent
from .runtime import Agent
from .safety import SafetyAgent
from .services import CoreServices, Coordinator
from .world import World
from .zone_agent import ZoneAgent


class DecisionLog:
    """Stores every DECISION_RECORD (component 14) and fills in outcomes for prediction quality."""

    def __init__(self, db: Db):
        self.db = db
        self.records: list[DecisionRecord] = []

    def __call__(self, rec: DecisionRecord) -> None:
        self.records.append(rec)
        self.db.execute("INSERT INTO decision_records (decision_id, agent, type, subject, level, sim_time, payload) "
                        "VALUES (?,?,?,?,?,?,?)", (rec.decision_id, rec.agent, rec.type.value, rec.subject, rec.level.value,
                                                   rec.sim_time, rec.model_dump_json()))

    def outcome(self, subject: str, actual_finish: float) -> None:
        """A task finished: fill in the actual finish of the decisions that predicted it (R4)."""
        self.db.execute("UPDATE decision_records SET actual_finish_sim = ? WHERE subject = ? "
                        "AND type IN ('ASSIGN','AWARD','PREEMPT') AND actual_finish_sim IS NULL", (actual_finish, subject))

    def record_outcome(self, decision_id: str, outcome: dict) -> None:
        """Later facts about one decision (R4): bids an advertisement received, how long a signal lasted ..."""
        self.db.execute("UPDATE decision_records SET outcome = ? WHERE decision_id = ?",
                        (json.dumps(outcome, sort_keys=True, default=str), decision_id))


class Simulation:
    def __init__(self, seed: int = 0, controller: Controller | str = Controller.BIOHIVE, config: Optional[Config] = None,
                 db_path: Optional[str] = None, deaf_workers: Iterable[str] = (), check_invariants_every: int = 1,
                 bus_delay_s: float = 0.0, bus_loss: float = 0.0, db_url: Optional[str] = None,
                 mqtt: Optional[dict] = None, est_path: Optional[str] = None):
        self.seed = seed
        self.controller = Controller(controller)
        self.cfg = config or Config()
        if db_url and db_url.startswith("postgresql://"):
            self.db = Db(db_url)                          # PostgreSQL: wiped and re-seeded for this run
            self.db.reset_postgres()
            self.db.load_schema()
            seedmod.seed_db(self.db, config=self.cfg)
        else:
            # in-memory SQLite by default: no temp files leak, and runs are faster (pass db_path to keep a file)
            self.db = seedmod.build(db_path or ":memory:", config=self.cfg)
        self.clock = SimClock()
        if mqtt is not None:                          # every message through a real MQTT 5 broker
            from .mqtt_bus import MqttBus
            self.bus = MqttBus(self.clock, **mqtt)
        else:
            self.bus = InMemoryBus(self.clock, seed=seed, delay_s=bus_delay_s, loss=bus_loss)
        self.world = World(self.db, self.cfg)
        self.est = EstimatorStore(self.db)
        self.est_path = est_path
        self.est_loaded = self.est.load(est_path) if (est_path and self.cfg["est_warm_start"]) else 0   # L1 warm start
        self.registry = ChangeRegistry(self.db)                                                      # L5
        self.rng = random.Random(seed)
        self.log = DecisionLog(self.db)

        self.core = CoreServices(self.db, self.bus, self.clock, self.cfg, self.log)
        self.ledger = self.core.ledger
        self.coordinator = Coordinator(self.core, self.bus, self.clock, self.cfg, self.log)
        coop = self.controller == Controller.BIOHIVE
        allocate = self.controller in (Controller.BIOHIVE, Controller.B3_NO_COOP)
        self.zones = {z.value: ZoneAgent(z.value, self.ledger, self.bus, self.clock, self.cfg, self.world, self.est,
                                         cooperation=coop, allocate=allocate, decision_sink=self.log,
                                         outcome_sink=self.log.outcome, seed=seed, registry=self.registry)
                      for z in ZoneId}
        for z in self.zones.values():
            z.snapshot_db = self.db                       # R3: snapshots every snapshot_s
        self.central = None
        if self.controller in (Controller.B1_GREEDY, Controller.B2_OPTIMIZER):
            self.central = CentralController(self.controller, self.ledger, self.bus, self.clock, self.cfg, self.world,
                                             self.est, self.log)
        rows = self.db.all("SELECT w.worker_id, w.resource_type, w.home_zone, w.capabilities, w.speed_mps, s.zone_id, "
                           "s.location_node, s.battery FROM workers w JOIN worker_status s USING (worker_id) ORDER BY w.worker_id")
        deaf = set(deaf_workers)
        self.resources = {r["worker_id"]: ResourceAgent(r, self.bus, self.clock, self.cfg, self.world, self.ledger, self.est,
                                                        seed=seed, deaf=r["worker_id"] in deaf, decision_sink=self.log,
                                                        registry=self.registry)
                          for r in rows}
        self.safety = SafetyAgent(self.ledger, self.bus, self.clock, self.cfg, self.world, self.log)
        self.console = Agent("dashboard", self.bus, self.clock, self.cfg)
        self.agents: list[Agent] = [self.core, self.safety, self.coordinator, *self.zones.values(),
                                    *([self.central] if self.central else []), *self.resources.values()]
        self.monitor = InvariantMonitor(self.db, self.world)
        self.check_every = max(1, check_invariants_every)
        self._ticks = 0
        self._order_n = 0
        for a in self.agents:                 # everyone announces itself at t=0
            a.tick(0.0)
        self.bus.pump()

    # ------------------------------------------------------------ time
    def step(self, dt: float = 1.0) -> None:
        self.clock.advance(dt)
        self.world.traffic.purge(self.clock.now())
        self.bus.pump()
        for a in self.agents:
            a.tick(dt)
            self.bus.pump()
        self._ticks += 1
        if self._ticks % self.check_every == 0:
            self.monitor.check(self.clock.now())
        self._since_flush = getattr(self, "_since_flush", 0.0) + dt
        if self._since_flush >= self.cfg["est_flush_s"] and self.ledger.available:   # L1
            self._since_flush = 0.0
            self.est.flush()

    def finish(self) -> None:
        """End of run: write estimators to the database, and to est_path for a later warm start (L1)."""
        if self.ledger.available:
            self.est.flush()
        if self.est_path:
            self.est.save(self.est_path)

    def run(self, seconds: float, dt: float = 1.0) -> None:
        for _ in range(int(round(seconds / dt))):
            self.step(dt)

    def run_until(self, predicate: Callable[[], bool], timeout: float = 600.0, dt: float = 1.0) -> bool:
        waited = 0.0
        while waited < timeout:
            if predicate():
                return True
            self.step(dt)
            waited += dt
        return predicate()

    # ------------------------------------------------------------ orders
    def submit_order(self, order_id: str, lines: list[tuple[str, int]], priority: Priority | str = Priority.NORMAL,
                     prefer_zones: Optional[list[str]] = None, due_in_s: Optional[float] = None) -> tuple[bool, str]:
        if prefer_zones:
            self.coordinator.prefer[order_id] = prefer_zones
        due = self.clock.now() + due_in_s if due_in_s is not None else None
        res = self.core.submit_order(order_id, lines, priority, due_sim=due)
        self.bus.pump()
        return res

    def random_order(self, priority_mix=(("NORMAL", 0.6), ("HIGH", 0.3), ("URGENT", 0.1)), max_lines: int = 3) -> tuple[bool, str]:
        self._order_n += 1
        skus = [r["sku"] for r in self.db.all("SELECT sku FROM products ORDER BY sku")]
        n = self.rng.randint(1, min(max_lines, len(skus)))
        lines = [(s, self.rng.randint(1, 3)) for s in self.rng.sample(skus, n)]
        r, acc = self.rng.random(), 0.0
        prio = "NORMAL"
        for p, w in priority_mix:
            acc += w
            if r <= acc:
                prio = p
                break
        return self.submit_order(f"ORD-{2000 + self._order_n}", lines, prio)

    def cancel_order(self, order_id: str) -> list[str]:
        r = self.core.cancel_order(order_id)
        self.bus.pump()
        return r

    # ------------------------------------------------------------ safety (16): what an operator does
    def safety_stop(self, scope: str = "ALL", target: Optional[str] = None, reason: str = "OPERATOR") -> None:
        """Publish SAFETY_STOP as the dashboard would (retained per target); the Safety Layer enforces it."""
        self.console.send(Event.SAFETY_STOP, SafetyCommand(scope=SafetyScope(scope), target=target, reason=reason))
        self.bus.pump()

    def safety_clear(self, scope: str = "ALL", target: Optional[str] = None, reason: str = "OPERATOR") -> None:
        self.console.send(Event.SAFETY_CLEAR, SafetyCommand(scope=SafetyScope(scope), target=target, reason=reason))
        self.bus.pump()

    # ------------------------------------------------------------ fault injection (SIM_COMMAND)
    def command(self, command: str, **params) -> None:
        self.console.send(Event.SIM_COMMAND, SimCommand(command=command, params=params))
        c, p = command, params
        if c == "MAKE_UNAVAILABLE":
            self.resources[p["worker_id"]].crash()
        elif c == "RESTORE":
            self.resources[p["worker_id"]].recover()
        elif c == "DISCONNECT_COORDINATOR":
            self.coordinator.crash()
        elif c == "DISCONNECT_ZONE":
            self.zones[p["zone"]].crash()
        elif c == "RECONNECT":
            target = self.zones[p["zone"]] if "zone" in p else self.coordinator
            target.recover()
        elif c == "FORCE_CONGESTION":
            self.world.forced[p["aisle"]] = float(p.get("occupancy", 0.9))
        elif c == "CLEAR_CONGESTION":
            self.world.forced.pop(p["aisle"], None)
        elif c == "BLOCK_AISLE":
            self.world.blocked.add(p["aisle"])
            self.world.invalidate()
        elif c == "UNBLOCK_AISLE":
            self.world.blocked.discard(p["aisle"])
            self.world.invalidate()
        elif c == "PARTITION":
            self.bus.set_partition(p["a"], p["b"], True)
        elif c == "HEAL":
            self.bus.set_partition(p["a"], p["b"], False)
        elif c == "SET_MESSAGE_LOSS":
            self.bus.loss = float(p["loss"])
        elif c == "SET_DELAY":
            self.bus.delay_s = float(p["delay_s"])
        elif c == "DATABASE_DOWN":
            self.ledger.available = False
        elif c == "DATABASE_UP":
            self.ledger.available = True
            self.ledger.grant_outage_grace(self.clock.now())
        elif c == "SHORT_STOCK":
            self.world.shortage[(p["sku"], p["location"])] = int(p["missing"])
        self.bus.pump()

    # ------------------------------------------------------------ queries
    def order_status(self, order_id: str) -> Optional[str]:
        r = self.db.one("SELECT status FROM orders WHERE order_id = ?", (order_id,))
        return r["status"] if r else None

    def task_states(self, order_id: Optional[str] = None) -> dict[str, str]:
        q, a = "SELECT task_id, state FROM tasks", ()
        if order_id:
            q, a = q + " WHERE order_id = ?", (order_id,)
        return {r["task_id"]: r["state"] for r in self.db.all(q + " ORDER BY task_id", a)}

    def holder_of(self, task_id: str) -> Optional[str]:
        t = self.ledger.task(task_id)
        return t["assigned_worker"] if t else None

    def all_orders_done(self) -> bool:
        return not self.db.one("SELECT 1 AS x FROM orders WHERE status NOT IN "
                               "('READY_FOR_DISPATCH','DISPATCHED','CANCELLED','FAILED','REJECTED')")

    def kpis(self) -> dict:
        from .kpis import compute
        return compute(self)
