"""Core services in one process for mode A (components 02, 03, 04, 10, 11, 23 stub) and the
Global Coordinator (09).

CoreServices ("core-services")
  * owns the Ledger and publishes what it reports (TASK_STATUS, TASK_RESERVED, LEASE_EXPIRED, ...)
  * lease-expiry and hold-expiry jobs every tick (component 10)
  * Worker Manager (04): writes resource telemetry, detects OFFLINE after 3 missed heartbeats
  * Order Management (03): submit_order() validates and SOFT-reserves; cancel_order()
  * Fulfilment (11): an order goes to packing (CONSOLIDATING) only when every pick and tote recovery is done
  * Packing and dispatch stub (23): pack_stations stations, a fixed pack_time_s per order (highest priority
    first, then oldest), quantities verified against staging, READY_FOR_DISPATCH with a label, then DISPATCHED
    dispatch_after_s later (staging stock leaves). Driven from the database every tick through Ledger commands

Coordinator ("global-coordinator")
  * plans RESERVED orders into tasks, preferring zones with the lowest forecast load
  * PRIORITY_UPDATE for URGENT orders, ARBITRATION_DECISION on ESCALATED (ranks ZONES, never workers)
  * can crash: orders then wait as RESERVED while zones keep working (scenario 5)
"""
from __future__ import annotations

from typing import Optional

from biohive_contracts import (
    AutonomyLevel, Capability, Config, DecisionType, Event, PRIORITY_WEIGHT, Priority, ResourceType, TaskType, WorkerStatus,
    ZoneId, topics,
)
from biohive_contracts.models import (
    ArbitrationDecision, Escalated, ForecastUpdate, FulfilmentProgress, OrderLine, OrderPayload, OrderPlan,
    PlannedTask, PriorityUpdate, ResourceHeartbeat, SystemStatus, TaskCreated, TaskStatus, WorkerStatusMsg,
)

from biohive_core.db import Db
from biohive_core.ledger import Conflict, Ledger, LedgerError, Rejected

from .runtime import Agent


def task_created_from_row(t: dict) -> TaskCreated:
    return TaskCreated(
        task_id=t["task_id"], order_id=t["order_id"], task_type=TaskType(t["task_type"]), owner_zone=ZoneId(t["owner_zone"]),
        location_id=t["location_id"], graph_node=t["graph_node"], sku=t["sku"], quantity=max(1, t["remaining_qty"] or t["quantity"] or 1),
        priority=Priority(t["priority"]), required_capabilities=[Capability(c) for c in t["required_caps"].split(",") if c],
        estimated_duration_s=t["est_duration_s"], deadline_sim=t["deadline_sim"])


class CoreServices(Agent):
    def __init__(self, db: Db, bus, clock, cfg: Config, decision_sink=None):
        super().__init__("core-services", bus, clock, cfg, decision_sink)
        self.db = db
        self.ledger = Ledger(db, cfg, publish=self._publish_from_ledger, actor="ledger")
        self.last_seen: dict[str, float] = {}
        self.offline: set[str] = set()
        self.ready: set[str] = set()                     # orders released to packing
        self._progress: dict[str, int] = {}
        self.pack_refusals: dict[str, str] = {}          # packing / dispatch steps the ledger refused (23)
        self.listen(topics.ALL_RESOURCE_STATUS)
        self.listen(topics.ALL_RESOURCE_PROGRESS)
        self.listen(topics.ALL_ZONE_TASKS)
        self.on(Event.WORKER_STATUS, self._on_worker_status)
        self.on(Event.RESOURCE_HEARTBEAT, self._on_heartbeat)
        self.on(Event.TASK_STATUS, self._on_task_status)

    def _publish_from_ledger(self, event: Event, payload, correlation_id: Optional[str]) -> None:
        self.send(event, payload, correlation_id=correlation_id)

    # ------------------------------------------------------------ orders (03)
    def submit_order(self, order_id: str, lines: list[tuple[str, int]], priority: Priority | str = Priority.NORMAL,
                     due_sim: Optional[float] = None) -> tuple[bool, str]:
        priority = Priority(priority)
        items = [OrderLine(sku=s, quantity=q) for s, q in lines] if all(q > 0 for _, q in lines) else []
        self.send(Event.ORDER_RECEIVED, OrderPayload(order_id=order_id, priority=priority, items=items), correlation_id=order_id)
        try:
            ok, reason = self.ledger.accept_order(order_id, lines, priority, now=self.clock.now(), due_sim=due_sim)
        except LedgerError as exc:
            ok, reason = False, str(exc)
        ev = Event.ORDER_ACCEPTED if ok else Event.ORDER_REJECTED
        self.send(ev, OrderPayload(order_id=order_id, priority=priority, items=items, reason=None if ok else reason),
                  correlation_id=order_id)
        return ok, reason

    def cancel_order(self, order_id: str, reason: str = "CUSTOMER_REQUEST") -> list[str]:
        returns = self.ledger.cancel_order(order_id, self.clock.now(), reason)
        self.send(Event.ORDER_CANCELLED, OrderPayload(order_id=order_id, reason=reason), correlation_id=order_id)
        return returns

    # ------------------------------------------------------------ worker manager (04)
    def _on_worker_status(self, env, p: WorkerStatusMsg) -> None:
        if p.status == WorkerStatus.OFFLINE:
            return
        self.last_seen[p.worker_id] = self.clock.now()
        self.offline.discard(p.worker_id)
        self.ledger.update_worker(p.worker_id, self.clock.now(), status=p.status.value, node=p.location,
                                  battery=p.battery, load=p.load, zone=p.zone.value)

    def _on_heartbeat(self, env, p: ResourceHeartbeat) -> None:
        self.last_seen[p.worker_id] = self.clock.now()
        if p.worker_id in self.offline:
            self.offline.discard(p.worker_id)
            self.ledger.update_worker(p.worker_id, self.clock.now(), status=p.status.value)

    def _check_offline(self) -> None:
        limit = self.cfg["heartbeat_s"] * self.cfg["offline_after_missed"]
        now = self.clock.now()
        for wid, seen in self.last_seen.items():
            if wid not in self.offline and now - seen > limit:
                self.offline.add(wid)
                self.ledger.update_worker(wid, now, status="OFFLINE")
                w = self.ledger.worker(wid)
                if w:
                    self.send(Event.WORKER_OFFLINE, WorkerStatusMsg(
                        worker_id=wid, resource_type=ResourceType(w["resource_type"]), home_zone=ZoneId(w["home_zone"]),
                        zone=ZoneId(w["zone_id"]), location=w["location_node"], status=WorkerStatus.OFFLINE, load=0.0,
                        capabilities=[Capability(c) for c in w["capabilities"].split(",")], active_task_id=w["active_task_id"],
                        battery=w["battery"], sim_time=now), correlation_id=wid)

    # ------------------------------------------------------------ fulfilment (11)
    def _on_task_status(self, env, p: TaskStatus) -> None:
        if p.state.value != "COMPLETED":
            return
        t = self.ledger.task(p.task_id)
        if t and t["order_id"]:
            self._check_order(t["order_id"])

    def _check_order(self, order_id: str) -> None:
        if order_id in self.ready:
            return
        o = self.db.one("SELECT status FROM orders WHERE order_id = ?", (order_id,))
        if not o or o["status"] in ("CANCELLED", "FAILED", "REJECTED", "READY_FOR_DISPATCH", "DISPATCHED"):
            return
        rows = self.db.all("SELECT task_id, owner_zone, sku, state FROM tasks WHERE order_id = ? AND task_type = 'PICKING' "
                           "AND state <> 'CANCELLED'", (order_id,))
        done = [r for r in rows if r["state"] == "COMPLETED"]
        prog = FulfilmentProgress(order_id=order_id, completed_tasks=len(done), total_tasks=len(rows),
                                  zones_done=sorted({ZoneId(r["owner_zone"]) for r in done}, key=str),
                                  missing_skus=[r["sku"] for r in rows if r["state"] != "COMPLETED"])
        if self.ledger.order_ready(order_id) and self.ledger.release_to_packing(order_id, self.clock.now()):
            self.ready.add(order_id)                       # every pick verified in staging: on to packing (23)
            self.send(Event.FULFILMENT_COMPLETE, prog, correlation_id=order_id)
        elif self._progress.get(order_id) != len(done):
            self._progress[order_id] = len(done)
            if done:
                self.db.execute("UPDATE orders SET status = 'PARTIALLY_PICKED' WHERE order_id = ? AND status = 'PICKING'", (order_id,))
            self.send(Event.FULFILMENT_PROGRESS, prog, correlation_id=order_id)

    # ------------------------------------------------------------ jobs
    def step(self, dt: float) -> None:
        if not self.ledger.available:
            return
        now = self.clock.now()
        self.ledger.expire_holds(now)
        self.ledger.expire_leases(now)
        self._check_offline()
        if int(now) % 5 == 0:          # catch orders whose last completion message was lost
            for r in self.db.all("SELECT order_id FROM orders WHERE status IN ('PICKING','PARTIALLY_PICKED')"):
                self._check_order(r["order_id"])
        self._pack_and_dispatch(now)

    # ------------------------------------------------------------ packing and dispatch (23, stub)
    def _pack_and_dispatch(self, now: float) -> None:
        """Fixed packing time per order at pack_stations stations; dispatch dispatch_after_s after packing.
        Read from the database every tick, so a restart or a lost message loses nothing."""
        cfg = self.cfg
        view = self.ledger.packing_view()
        for o in view["PACKING"]:
            if now - o["since"] >= cfg["pack_time_s"]:
                self._ledger_step(self.ledger.finish_packing, o["order_id"], now)
        waiting = sorted(view["CONSOLIDATING"], key=lambda o: (-PRIORITY_WEIGHT[Priority(o["priority"])], o["since"],
                                                                o["order_id"]))
        free = int(cfg["pack_stations"]) - len(self.ledger.stations_in_use())
        for o in waiting[:max(0, free)]:
            if self._ledger_step(self.ledger.start_packing, o["order_id"], now) and cfg["pack_time_s"] <= 0:
                self._ledger_step(self.ledger.finish_packing, o["order_id"], now)
        for o in view["READY_FOR_DISPATCH"]:
            if o["ready_sim"] is not None and now - o["ready_sim"] >= cfg["dispatch_after_s"]:
                self._ledger_step(self.ledger.dispatch_order, o["order_id"], now)

    def _ledger_step(self, command, order_id: str, now: float) -> bool:
        try:
            command(order_id, now)
            return True
        except (Rejected, Conflict) as exc:            # e.g. VERIFY_FAILED: the order waits, counted once
            key = f"{command.__name__}:{order_id}"
            if key not in self.pack_refusals:
                self.pack_refusals[key] = str(exc)
            return False

    def on_heartbeat(self) -> None:
        self.heartbeat()


class Coordinator(Agent):
    """Global Coordinator (09). Never selects workers (rule 2)."""

    def __init__(self, core: CoreServices, bus, clock, cfg: Config, decision_sink=None):
        super().__init__("global-coordinator", bus, clock, cfg, decision_sink)
        self.core, self.ledger, self.db = core, core.ledger, core.db
        self.zone_load: dict[str, float] = {}
        self.prefer: dict[str, list[str]] = {}          # order -> preferred zones (scenario hook)
        self.listen(topics.ALL_ZONE_FORECAST)
        self.listen(topics.GLOBAL_ARBITRATION)
        self.on(Event.FORECAST_UPDATE, self._on_forecast)
        self.on(Event.ESCALATED, self._on_escalated)

    def _on_forecast(self, env, p: ForecastUpdate) -> None:
        self.zone_load[p.zone.value] = p.load_300s

    def _on_escalated(self, env, p: Escalated) -> None:
        if p.level != AutonomyLevel.L2:
            return
        ranking = sorted((ZoneId(z) for z in "ABCD"), key=lambda z: (self.zone_load.get(z.value, 0.0), z.value))
        self.decision(DecisionType.ESCALATE, p.subject, ranking[0].value,
                      "rank zones by forecast load (arbitrates zones, not workers)", level=AutonomyLevel.L2)
        self.send(Event.ARBITRATION_DECISION, ArbitrationDecision(subject=p.subject, ranking=ranking,
                                                                  reason="lowest forecast load first", sim_time=self.clock.now()))

    def plan_waiting_orders(self) -> None:
        now = self.clock.now()
        for o in self.db.all("SELECT order_id, priority, due_sim FROM orders WHERE status = 'RESERVED' ORDER BY arrival_sim"):
            try:
                tasks = self.ledger.plan_order(o["order_id"], now, zone_rank=self.zone_load,
                                               zone_preference=self.prefer.get(o["order_id"]))
            except (Rejected, Conflict, LedgerError):
                self.stats["plan_failed"] += 1
                continue
            plan = OrderPlan(order_id=o["order_id"], priority=Priority(o["priority"]),
                             zones=sorted({ZoneId(t["owner_zone"]) for t in tasks}, key=str), due_sim=o["due_sim"],
                             tasks=[PlannedTask(task_id=t["task_id"], zone=ZoneId(t["owner_zone"]), location_id=t["location_id"],
                                                graph_node=t["graph_node"], sku=t["sku"], quantity=t["quantity"]) for t in tasks])
            self.send(Event.ORDER_PLAN, plan, correlation_id=o["order_id"])
            for t in tasks:
                self.send(Event.TASK_CREATED, task_created_from_row(t), correlation_id=o["order_id"])
            if o["priority"] == "URGENT":
                self.send(Event.PRIORITY_UPDATE, PriorityUpdate(order_id=o["order_id"], priority=Priority.URGENT),
                          correlation_id=o["order_id"])

    def step(self, dt: float) -> None:
        if self.ledger.available:
            self.plan_waiting_orders()

    def on_heartbeat(self) -> None:
        self.heartbeat()
        self.send(Event.SYSTEM_STATUS, SystemStatus(coordinator=self.mode, database_ok=self.ledger.available,
                                                    sim_time=self.clock.now()))
