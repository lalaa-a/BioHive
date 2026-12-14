"""Resource Agent (component 26): one per human worker or AMR. The "individual forager".

Messages and ledger calls (rule 11: executor reports, owner writes):
  AWARD (resources/<R>/commands) ... confirm within the lease -> CONFIRM to the owner zone,
                                     or DECLINE (busy, battery, offline)
     queued=True ................... look-ahead task (07 A1): kept until the current task is done,
                                     then CONFIRMed (resent until the owner accepts it)
     batch_id ...................... pick batch (07 A2): every member is CONFIRMed at once and
                                     done in the award's sequence
     busy, but the ledger says my task was taken away (URGENT pre-emption, 07 G) -> drop it, take the new one
  travel (08) ...................... route of lowest alpha L + beta G + gamma K (ROUTE_UPDATE); aisle slots
                                     booked for reservation_horizon_s; an aisle is entered only through the
                                     gate of the reservation table (movement.py), in the spec's yield order;
                                     MOVEMENT_INTENT to neighbours at every edge, and speed matched to a
                                     slower mover ahead in a wide aisle; waits (yield_wait_s) before entering
                                     a nearly full aisle and says so with MOVEMENT_ALERT(kind=YIELD) (06 S1)
     waiting at a full aisle ....... after movement_refresh_s: re-book or take a better route (CONFLICT);
                                     after stop_escalate_s: MOVEMENT_ALERT(kind=STOPPED) and a route around it;
                                     in a wait-for cycle, the lowest-priority mover backs off into its aisle's
                                     passing node for deadlock_backoff_s (DEADLOCK_RESOLVED), then re-plans
     CONGESTION / AISLE_BLOCKED .... re-plan at the next node only if the route cost changes by > replan_threshold
  arrival .......................... TASK_PROGRESS(TRAVEL, measured duration) for learning (L2), then
                                     TASK_PROGRESS(STARTED) -> owner moves task to IN_PROGRESS
  pick ............................. Ledger.confirm_line (its OWN bound lines only); a hidden
                                     shortage -> Ledger.report_short; then TASK_PROGRESS(LINE_CONFIRMED)
  every lease_renew_s .............. Ledger.renew_lease; refused -> the task is no longer mine: drop it
  every heartbeat_s ................ RESOURCE_HEARTBEAT + WORKER_STATUS (retained)
  ledger down ...................... picks are queued as FACTS and replayed later (rule 12)
  WORKER_LOANED (pre-emptive) ...... walk to the borrower's hub and work for that zone (L6);
                                     WORKER_RETURNED -> back home
  idle ............................. self-selects low-priority work (response thresholds, shared
                                     definitions in scoring.py, 07 E / A8); AMRs opportunity-charge at the hub
"""
from __future__ import annotations

import math
import random
import zlib
from typing import Optional

from biohive_contracts import (
    Capability, Config, DecisionType, Event, FactType, Priority, ResourceType, SELF_SELECT_TYPES, Severity, TaskType,
    WorkerStatus, ZoneId, self_select_probability, stimulus, theta_after_idle, theta_after_work, topics,
)
from biohive_contracts.models import (
    Award, Confirm, Decline, Fact, LeaseEvent, MovementAlert, MovementIntent, OptionScore, ResourceHeartbeat,
    RouteUpdate, Signal, TaskCreated, TaskProgress, WorkerLoan, WorkerLocation, WorkerStatusMsg,
)
from biohive_core.ledger import Conflict, Ledger, LedgerError, Rejected

from .learning import ChangeRegistry, EstimatorStore
from .movement import mover_priority
from .runtime import Agent
from .safety import SafetyView

STOP_SYNC_S = 5.0                                      # how often a resource reads the active stops
from .world import World

IDLE, CONFIRMING, TRAVEL, PICK, RETURN, CHARGE = "IDLE", "CONFIRMING", "TRAVEL", "PICK", "RETURN", "CHARGE"
CONFIRM_RESEND_S = 2.0


class ResourceAgent(Agent):
    def __init__(self, row: dict, bus, clock, cfg: Config, world: World, ledger: Ledger, est: EstimatorStore,
                 seed: int = 0, deaf: bool = False, pick_noise: float = 0.2, decision_sink=None,
                 registry: Optional[ChangeRegistry] = None):
        super().__init__(f"resource-{row['worker_id']}", bus, clock, cfg, decision_sink)
        self.id = row["worker_id"]
        self.rtype = ResourceType(row["resource_type"])
        self.home_zone = ZoneId(row["home_zone"])
        self.zone = ZoneId(row["zone_id"])
        self.caps = [Capability(c) for c in row["capabilities"].split(",")]
        self.speed = float(row["speed_mps"])
        self.node = row["location_node"]
        self.battery: Optional[float] = row["battery"]
        self.world, self.ledger, self.est = world, ledger, est
        self.registry = registry
        self.rng = random.Random(seed * 1_000_003 + zlib.crc32(self.id.encode()))
        self.deaf, self.pick_noise = deaf, pick_noise

        self.status = WorkerStatus.AVAILABLE
        self.phase = IDLE
        self.task: Optional[TaskCreated] = None
        self.reservation: Optional[str] = None
        self.owner_zone: Optional[ZoneId] = None
        self.queued: Optional[tuple[TaskCreated, str, ZoneId]] = None      # look-ahead task (A1)
        self.batch: list[tuple[TaskCreated, str, ZoneId]] = []             # rest of the pick batch (A2)
        self.batch_id: Optional[str] = None
        self.confirming: dict[str, tuple[str, ZoneId, float]] = {}         # task -> (rsv, owner, last CONFIRM)
        self.award_msg: dict[str, str] = {}                                 # task -> AWARD message id (CONFIRM's causation)
        self.loan_zone: Optional[ZoneId] = None                            # pre-emptive loan target (L6)
        self.path: list[str] = []
        self.edge_progress = 0.0
        self.timer = 0.0
        self.pick_s = 0.0
        self.task_t0 = 0.0
        self.busy_s = 0.0
        self.dist_m = 0.0
        self.facts: list[Fact] = []
        self.done_locally: set[str] = set()
        self.congested: set[str] = set()
        self._since_renew = 0.0
        self._since_loc = 0.0
        self._leg_from: Optional[str] = None
        self._leg_t0 = 0.0
        self._yield_until = 0.0
        self._yielded_for: Optional[str] = None
        self._alert_n = 0
        self.offers: dict[str, tuple[TaskCreated, float]] = {}
        self.theta = {t.value: 0.5 for t in SELF_SELECT_TYPES}
        self._theta_logged = dict(self.theta)
        self.safety = SafetyView()                      # stops heard on biohive/safety/+ (16)
        self.task_held = False                          # my task is ON_HOLD in the ledger
        self._status_before_halt: Optional[WorkerStatus] = None
        self._since_hold_check = 0.0
        self._since_stop_sync = 0.0
        # movement (08)
        self.traffic = world.traffic
        self._on_edge = False                           # passed the gate of path[0]: holding it, moving along the edge
        self._edge_speed = self.speed
        self._wait_since: Optional[float] = None
        self._refreshed = self._escalated = False
        self._backoff_until = 0.0
        self._replan: Optional[str] = None              # reason for a re-plan due at the next node
        self.intents: dict[str, MovementIntent] = {}    # neighbours' last MOVEMENT_INTENT

        self._patterns = [topics.resource_topic(self.id, "commands"), topics.ALL_ZONE_SIGNALS, topics.ALL_ZONE_TASKS,
                          topics.ALL_ZONE_ASSISTANCE, topics.ALL_SAFETY, topics.MOVEMENT_INTENT]
        for pattern in self._patterns:
            self.listen(pattern)
        self.on(Event.AWARD, self._on_award)
        self.on(Event.BID_LOST, lambda e, p: None)
        self.on(Event.CONGESTION, self._on_signal)
        self.on(Event.CONGESTION_CLEARED, self._on_signal)
        self.on(Event.AISLE_BLOCKED, self._on_signal)
        self.on(Event.TASK_CREATED, self._on_task_created)
        self.on(Event.TASK_ACCEPTED, self._on_accepted)
        self.on(Event.WORKER_LOANED, self._on_loaned)
        self.on(Event.WORKER_RETURNED, self._on_returned)
        self.on(Event.SAFETY_STOP, lambda e, p: self.safety.apply(e.event, p))
        self.on(Event.SAFETY_CLEAR, lambda e, p: self.safety.apply(e.event, p))
        self.on(Event.TASK_STATUS, self._on_task_status)
        self.on(Event.MOVEMENT_INTENT, self._on_intent)

    # ------------------------------------------------------------ status messages
    def remaining_s(self) -> float:
        """Seconds of committed work left: current task (travel + pick) plus the rest of the batch."""
        if not self.task:
            return 0.0
        left = max(0.0, self.pick_s) if self.phase == PICK else self.task.estimated_duration_s
        travel = self.world.distance(self.node, self.task.graph_node) / self.speed
        cur = self.task.graph_node
        for t, _, _ in self.batch:
            travel += self.world.distance(cur, t.graph_node) / self.speed
            left += t.estimated_duration_s
            cur = t.graph_node
        return max(0.0, left + travel)

    def load(self) -> float:
        return max(0.0, min(1.0, self.remaining_s() / self.cfg["zone_load_horizon_s"]))

    def status_msg(self, status: Optional[WorkerStatus] = None) -> WorkerStatusMsg:
        rem = self.remaining_s()
        return WorkerStatusMsg(
            worker_id=self.id, resource_type=self.rtype, home_zone=self.home_zone, zone=self.zone, location=self.node,
            status=status or self.status, load=max(0.0, min(1.0, rem / self.cfg["zone_load_horizon_s"])),
            queue_s=round(rem, 3), capabilities=self.caps,
            active_task_id=self.task.task_id if self.task else None,
            queued_task_id=self.queued[0].task_id if self.queued else None,
            battery=None if self.battery is None else round(max(0.0, min(1.0, self.battery)), 4), sim_time=self.clock.now())

    def publish_status(self) -> None:
        self.send(Event.WORKER_STATUS, self.status_msg(), correlation_id=self.id)

    def on_heartbeat(self) -> None:
        self.send(Event.RESOURCE_HEARTBEAT, ResourceHeartbeat(
            worker_id=self.id, status=self.status, active_task_id=self.task.task_id if self.task else None,
            battery=None if self.battery is None else round(max(0.0, min(1.0, self.battery)), 4), sim_time=self.clock.now()))
        self.publish_status()

    # ------------------------------------------------------------ handlers
    def _on_signal(self, env, p: Signal) -> None:
        if not p.aisle:
            return
        before = set(self.congested)
        if p.signal.value in ("CONGESTION", "AISLE_BLOCKED"):
            self.congested.add(p.aisle)
        else:
            self.congested.discard(p.aisle)
        if self.congested != before and self.path and self._replan is None:
            self._replan = "BLOCKED" if p.signal.value == "AISLE_BLOCKED" else "CONGESTION"   # checked at the next node

    def _on_intent(self, env, p: MovementIntent) -> None:
        if p.worker_id != self.id:
            self.intents[p.worker_id] = p

    def _on_task_created(self, env, p: TaskCreated) -> None:
        if p.task_type in SELF_SELECT_TYPES:
            self.offers[p.task_id] = (p, self.clock.now())

    def _decline(self, env, p: Award, reason: str) -> None:
        self.award_msg.pop(p.task_id, None)
        self.send(Event.DECLINE, Decline(task_id=p.task_id, reservation_id=p.reservation_id, worker_id=self.id,
                                         reason=reason), correlation_id=p.task_id, zone=p.owner_zone.value,
                  causation_id=env.message_id)

    def _still_mine(self, task_id: str) -> Optional[bool]:
        """Ledger view of my current task; None when the ledger cannot say."""
        if not self.ledger.available:
            return None
        row = self.ledger.task(task_id)
        return bool(row) and row["assigned_worker"] == self.id and row["state"] in ("RESERVED", "ACCEPTED", "IN_PROGRESS",
                                                                                  "ON_HOLD")

    def _on_accepted(self, env, p) -> None:
        if p.worker_id == self.id:
            self.confirming.pop(p.task_id, None)
            self.award_msg.pop(p.task_id, None)

    def _on_award(self, env, p: Award) -> None:
        if p.worker_id != self.id or self.deaf:
            return
        self.award_msg[p.task_id] = env.message_id
        mine = {self.task.task_id} if self.task else set()
        mine |= {t.task_id for t, _, _ in self.batch} | ({self.queued[0].task_id} if self.queued else set())
        if p.task_id in mine:
            return                                        # duplicate award for my own task
        if self.status in (WorkerStatus.OFFLINE, WorkerStatus.UNAVAILABLE):
            return self._decline(env, p, "BUSY")
        if self.rtype == ResourceType.AMR and not self._energy_ok(p.task):
            return self._decline(env, p, "BATTERY_INSUFFICIENT")
        if p.batch_id and self.task is not None and p.batch_id == self.batch_id:
            self.batch.append((p.task, p.reservation_id, p.owner_zone))       # later stop of my batch: confirm now
            self._confirm(p.task.task_id, p.reservation_id, p.owner_zone)
            self.publish_status()
            return
        if p.queued:
            if self.task is None:                          # my live task is already done: confirm at once
                return self._take(p.task, p.reservation_id, p.owner_zone)
            if self.queued is not None or self.batch:
                return self._decline(env, p, "QUEUE_FULL")
            self.queued = (p.task, p.reservation_id, p.owner_zone)
            self.publish_status()
            return
        if self.task is not None:
            if self.phase in (CONFIRMING, TRAVEL) and not self.batch and self.queued is None \
                    and self._still_mine(self.task.task_id) is False:
                self.stats["preempted"] += 1               # URGENT work took my not-started task (07 G)
                self._drop("PREEMPTED", keep_zone=True)
            else:
                return self._decline(env, p, "BUSY")
        self.batch_id = p.batch_id
        self._take(p.task, p.reservation_id, p.owner_zone)

    def _take(self, task: TaskCreated, reservation_id: str, owner: ZoneId) -> None:
        self.task, self.reservation, self.owner_zone = task, reservation_id, owner
        self.status = WorkerStatus.ASSIGNED
        self.phase = CONFIRMING
        self.timer = self.cfg["human_accept_delay_s"] if self.rtype == ResourceType.HUMAN else 0.0
        self.task_t0 = self.clock.now()
        self.zone = owner
        self._since_renew = 0.0

    def _confirm(self, task_id: str, rsv: str, owner: ZoneId) -> None:
        self.send(Event.CONFIRM, Confirm(task_id=task_id, reservation_id=rsv, worker_id=self.id),
                  correlation_id=task_id, zone=owner.value, causation_id=self.award_msg.get(task_id))
        self.confirming[task_id] = (rsv, owner, self.clock.now())

    def _energy_ok(self, task: TaskCreated) -> bool:
        if self.battery is None:
            return True
        d = self.world.distance(self.node, task.graph_node) + self.world.distance(task.graph_node, f"{self.home_zone}-HUB")
        need = d * self.cfg["battery_drain_per_m"] + 0.10
        return self.battery - need >= self.cfg["battery_min_for_task"] - 0.10 and self.battery >= self.cfg["battery_min_for_task"]

    # ------------------------------------------------------------ loans (L6)
    def base_zone(self) -> ZoneId:
        return self.loan_zone or self.home_zone

    def _on_loaned(self, env, p: WorkerLoan) -> None:
        if p.worker_id != self.id:
            return
        if not p.preemptive:
            self.loan_zone = None                          # a task loan replaces any pre-emptive one
            return
        self.loan_zone = p.to_zone
        if self.task is None:
            self.zone = p.to_zone
            self._go_base()

    def _on_returned(self, env, p: WorkerLoan) -> None:
        if p.worker_id != self.id or not p.preemptive or self.loan_zone != p.to_zone:
            return
        self.loan_zone = None
        if self.task is None:
            self.zone = self.home_zone
            self._go_base()

    def _go_base(self) -> None:
        if self.phase in (IDLE, RETURN):
            self._route_to(f"{self.base_zone()}-HUB")
            self.phase = RETURN if self.path else IDLE
        self.publish_status()

    # ------------------------------------------------------------ lifecycle
    def crash(self) -> None:
        super().crash()
        self.world.leave_all(self.id)
        self.traffic.release_all(self.id)               # a crashed mover leaves the floor, as for occupancy

    def recover(self) -> None:
        super().recover()
        self._drop("RESTORED")
        self._rejoin_floor()
        self.status = WorkerStatus.AVAILABLE
        self.publish_status()

    def _rejoin_floor(self) -> None:
        """Back on the floor where I stopped: take my aisle's slot, else its passing node, else my base hub."""
        tr, node = self.traffic, self.node
        if tr.capacity(node) is None:
            return
        if tr.can_enter(self.id, node, self.clock.now(), 0.0, self._prio())[0]:
            tr.enter(self.id, node, self.clock.now() + 1)
        elif tr.pocket_free(node):
            tr.to_pocket(self.id, node)
        else:
            self.node = f"{self.base_zone()}-HUB"
            self.world.enter(self.id, self.node)

    def _drop(self, why: str, keep_zone: bool = False) -> None:
        self.stats[f"dropped_{why}"] += 1
        if self.task:
            self.confirming.pop(self.task.task_id, None)
        if why != "PREEMPTED":
            self.queued, self.batch, self.batch_id = None, [], None
            self.confirming.clear()
        self.task, self.reservation, self.owner_zone = None, None, None
        self.phase, self.path, self.status = IDLE, [], WorkerStatus.AVAILABLE
        self._stop_moving()
        if not keep_zone:
            self.zone = self.base_zone()

    def _stop_moving(self) -> None:
        """No route any more: stand at my node (keeping only its slot) and forget bookings and waits."""
        self.edge_progress, self._on_edge, self._replan = 0.0, False, None
        self._wait_since, self._refreshed, self._escalated = None, False, False
        self.traffic.keep_only(self.id, {self.node})
        self.traffic.clear_bookings(self.id)
        self.traffic.stop_waiting(self.id)

    # ------------------------------------------------------------ tick
    # ------------------------------------------------------------ safety (16)
    def _on_task_status(self, env, p) -> None:
        if self.task is not None and p.task_id == self.task.task_id and p.worker_id == self.id:
            if p.state.value == "ON_HOLD":
                self.task_held = True
            elif p.previous is not None and p.previous.value == "ON_HOLD":
                self._unhold()

    def _unhold(self) -> None:
        self.task_held = False
        self._since_renew = self.cfg["lease_renew_s"]       # renew at once: the resumed lease may be short

    def halt_reason(self) -> Optional[str]:
        """Why I must not move or pick now, or None. Covers me, where I stand, and where my task is."""
        if self.task is None:
            self.task_held = False
        why = (self.safety.blocks(zone=str(self.zone), node=self.node, worker=self.id)
               or self.safety.blocks(zone=self.world.zone_of.get(self.node)))       # where I physically stand
        if why is None and self.task is not None:
            why = self.safety.blocks(zone=self.world.zone_of.get(self.task.graph_node), node=self.task.graph_node)
        return why or ("TASK_ON_HOLD" if self.task_held else None)

    def on_recover(self) -> None:
        """Forget stops heard before the crash; re-subscribing redelivers the retained stop or clear of every
        target, and _sync_stops() adds any stop the database holds."""
        self.safety = SafetyView()
        self._since_stop_sync = STOP_SYNC_S
        if hasattr(self.bus, "unsubscribe_owner"):
            self.bus.unsubscribe_owner(self.name)
            for pattern in self._patterns:
                self.listen(pattern)

    def _sync_stops(self, dt: float) -> None:
        """A lost SAFETY_STOP must not let me work in a stopped place: every few seconds copy the stops the
        database holds. A stop learned this way goes when the database drops it; a stop I heard on the
        bus goes only with its SAFETY_CLEAR, so a lost clear errs on the safe side."""
        self._since_stop_sync += dt
        if self._since_stop_sync < STOP_SYNC_S or not self.ledger.available:
            return
        self._since_stop_sync = 0.0
        try:
            rows = self.ledger.active_stops()
        except LedgerError:
            return
        live = {r["stop_key"] for r in rows}
        for key, stop in list(self.safety.stops.items()):
            if stop.get("src") == "db" and key not in live:
                del self.safety.stops[key]
        for r in rows:
            self.safety.stops.setdefault(r["stop_key"], {"stop_key": r["stop_key"], "scope": r["scope"],
                                                         "target": r["target"], "src": "db"})

    def _check_hold(self, dt: float) -> None:
        """A lost TASK_STATUS must not leave me halted: ask the ledger every few seconds."""
        self._since_hold_check += dt
        if not self.task_held or self._since_hold_check < 5 or not self.ledger.available:
            return
        self._since_hold_check = 0.0
        row = self.ledger.task(self.task.task_id)
        if not row or row["state"] != "ON_HOLD":
            self._unhold()

    def step(self, dt: float) -> None:
        self._step(dt)
        now = self.clock.now()
        self.traffic.extend(self.id, now)               # a slot is kept while I am still in it
        self.traffic.report(self.id, self.node, self.path[0] if (self._on_edge and self.path) else None)
        if len(self.intents) > 4 * self.cfg["movement_neighbors_k"]:
            self.intents = {w: i for w, i in self.intents.items() if now - i.sim_time < 60}

    def _step(self, dt: float) -> None:
        self._sync_stops(dt)
        why = self.halt_reason()
        if why:
            if self.status != WorkerStatus.PAUSED:
                self._status_before_halt = self.status
                self.status = WorkerStatus.PAUSED
                self.stats["safety_halts"] += 1
                self.publish_status()
            self._renew(dt)                                 # keep my lease; an ON_HOLD lease is paused anyway
            self._resend_confirms()
            if self.phase == CONFIRMING:                    # confirming is a message, not a movement
                self.timer -= dt
                if self.timer <= 0:
                    self._confirm(self.task.task_id, self.reservation, self.owner_zone)
                    self._start_leg()
            self._check_hold(dt)
            return
        if self.status == WorkerStatus.PAUSED and self._status_before_halt is not None:
            self.status, self._status_before_halt = self._status_before_halt, None
            self.publish_status()
        if self.task is not None:
            self.busy_s += dt
        self._replay_facts()
        self._renew(dt)
        self._resend_confirms()
        if self.phase == CONFIRMING:
            self.timer -= dt
            if self.timer <= 0:
                self._confirm(self.task.task_id, self.reservation, self.owner_zone)
                self._start_leg()
                self.publish_status()
        elif self.phase in (TRAVEL, RETURN):
            self._walk(dt)
        elif self.phase == PICK:
            self._pick(dt)
        elif self.phase == CHARGE:
            self.battery = min(1.0, self.battery + self.cfg["battery_charge_per_s"] * dt)
            if self.battery >= 0.95:
                self.phase, self.status = IDLE, WorkerStatus.AVAILABLE
                self.publish_status()
        if self.phase == IDLE and self.task is None:
            self._idle(dt)
        self._since_loc += dt
        if self._since_loc >= 5 and self.phase in (TRAVEL, RETURN):
            self._since_loc = 0.0
            x, y = self.world.position(self.node)
            self.send(Event.WORKER_LOCATION, WorkerLocation(worker_id=self.id, node=self.node, x=x, y=y,
                                                            speed_mps=self.speed, sim_time=self.clock.now()))

    def _start_leg(self) -> None:
        mid_edge = self._on_edge and self.edge_progress > 0
        self._route_to(self.task.graph_node)
        self.phase = TRAVEL
        # a leg that starts part-way along an edge is not a node-to-node time: do not learn from it (L2)
        self._leg_from, self._leg_t0 = (None if mid_edge else self.node), self.clock.now()

    def _resend_confirms(self) -> None:
        """A CONFIRM can be refused while the owner has not activated a queued task yet, or be lost:
        resend it every CONFIRM_RESEND_S until TASK_ACCEPTED, while the task is still mine and RESERVED."""
        if not self.confirming or not self.ledger.available:
            return
        now = self.clock.now()
        for tid, (rsv, owner, last) in sorted(self.confirming.items()):
            if now - last < CONFIRM_RESEND_S:
                continue
            row = self.ledger.task(tid)
            if row and row["assigned_worker"] == self.id and row["reservation_id"] == rsv and row["state"] == "RESERVED":
                self.stats["confirm_resent"] += 1
                self._confirm(tid, rsv, owner)
            else:
                self.confirming.pop(tid, None)

    def _renew(self, dt: float) -> None:
        if self.task is None or self.phase == CONFIRMING:
            return
        self._since_renew += dt
        if self._since_renew < self.cfg["lease_renew_s"]:
            return
        self._since_renew = 0.0
        for t, rsv, owner in list(self.batch):            # later stops of a batch are leased too
            try:
                self.ledger.renew_lease(t.task_id, self.id, self.clock.now())
            except Rejected:
                row = self.ledger.task(t.task_id)
                if not row or row["state"] not in ("RESERVED", "ON_HOLD") or row["assigned_worker"] != self.id:
                    self.batch.remove((t, rsv, owner))
            except LedgerError:
                pass
        try:
            lease = self.ledger.renew_lease(self.task.task_id, self.id, self.clock.now())
            self.send(Event.LEASE_RENEWED, LeaseEvent(task_id=self.task.task_id, owner_zone=self.owner_zone,
                                                      worker_id=self.id, reservation_id=self.reservation,
                                                      lease_expires_sim=lease), correlation_id=self.task.task_id)
        except Rejected:
            row = self.ledger.task(self.task.task_id)
            if row and row["state"] == "RESERVED" and row["assigned_worker"] == self.id:
                return                                     # owner has not processed CONFIRM yet
            if row and row["state"] == "ON_HOLD" and row["assigned_worker"] == self.id:
                self.task_held = True                      # safety stop: still mine, lease paused
                return
            self.world.leave_all(self.id)
            self._drop("LEASE_LOST")
        except LedgerError:
            pass                                           # ledger down: keep working (DEGRADED)

    # ------------------------------------------------------------ movement (08)
    def _prio(self):
        urgent = self.task is not None and self.task.priority == Priority.URGENT
        return mover_priority(self.id, self.rtype == ResourceType.AMR, urgent)

    def _route_to(self, target: str, reason: str = "INITIAL", avoid: tuple = ()) -> None:
        """Plan the route of lowest alpha L + beta G + gamma K, book its aisle slots and publish ROUTE_UPDATE.
        Mid-edge, the edge is finished first and the new route starts at its end."""
        pen = self.cfg["congestion_edge_penalty"]
        mid = self._on_edge and self.edge_progress > 0 and self.path
        if mid and self.world.g.has_edge(self.path[0], self.node):
            back, _ = self.world.route(self.node, target, self.congested, pen, avoid)
            ahead, _ = self.world.route(self.path[0], target, self.congested, pen, avoid)
            left = self.world.edge_len(self.node, self.path[0]) - self.edge_progress
            if back and (not ahead or self.edge_progress + self.world.path_cost(back, self.congested, pen)
                         < left + self.world.path_cost(ahead, self.congested, pen)):
                head = self.path[0]                     # turn around on the edge: I hold both ends already
                self.node, self.path = head, [self.node]
                self.edge_progress = self.world.edge_len(head, self.path[0]) - self.edge_progress
                self.stats["turned_back"] += 1
        start = self.path[0] if mid else self.node
        path, _ = self.world.route(start, target, self.congested, pen, avoid)
        if not path and avoid:
            path, _ = self.world.route(start, target, self.congested, pen)
        if mid:
            self.path = list(path) if path else [start]        # a copy: route() returns its cached list
        else:
            if self._on_edge:                              # gate passed but not moved yet: give the slot back
                self.traffic.keep_only(self.id, {self.node})
            self.path, self.edge_progress, self._on_edge = path[1:], 0.0, False
        self._wait_since, self._refreshed, self._escalated = None, False, False
        self.traffic.stop_waiting(self.id)
        self.traffic.clear_bookings(self.id)
        waits = self._book_ahead()
        if self.path:
            self._publish_route([self.node] + self.path, reason, waits)

    def _publish_route(self, nodes: list[str], reason: str, waits: float) -> None:
        cfg, pen = self.cfg, self.cfg["congestion_edge_penalty"]
        L, G, K = self.world.path_terms(nodes, self.congested, pen)
        sp = self.speed
        self.send(Event.ROUTE_UPDATE, RouteUpdate(
            worker_id=self.id, task_id=self.task.task_id if self.task else None, path=nodes, distance_m=round(L, 3),
            time_s=round(L / sp + waits, 3), cost=round((cfg["route_alpha"] * L + cfg["route_beta"] * G
                                                        + cfg["route_gamma"] * K) / sp, 3),
            congestion_cost=round(cfg["route_beta"] * G / sp, 3), risk_cost=round(cfg["route_gamma"] * K / sp, 3),
            reason=reason), correlation_id=self.task.task_id if self.task else self.id)

    def _dwell_at(self, node: str) -> float:
        if self.phase in (TRAVEL, CONFIRMING) and self.task is not None and node == self.task.graph_node:
            return float(self.task.estimated_duration_s)
        return 0.0

    def _book_ahead(self) -> float:
        """Book the aisle slots of my route for the next reservation_horizon_s (cooperative planning).
        Returns the planned waits in seconds."""
        tr, now = self.traffic, self.clock.now()
        horizon, prio, sp = now + self.cfg["reservation_horizon_s"], self._prio(), self.speed
        t, waits, prev, nodes = now, 0.0, self.node, list(self.path)
        if self._on_edge and nodes:
            t += max(0.0, self.world.edge_len(prev, nodes[0]) - self.edge_progress) / self._edge_speed
            prev = nodes.pop(0)
        for i, v in enumerate(nodes):
            if t > horizon:
                break
            edge_t = self.world.edge_len(prev, v) / sp
            if tr.capacity(v) is not None and not tr.holds_node(self.id, v):
                out_t = self.world.edge_len(v, nodes[i + 1]) / sp if i + 1 < len(nodes) else edge_t
                got = tr.book(self.id, v, t, t + edge_t + self._dwell_at(v) + out_t, prio, now)
                if got is None:
                    break
                waits += got - t
                t = got
            t += edge_t
            prev = v
        return waits

    def _maybe_replan(self) -> None:
        """At a node: re-plan only when the route cost changed by more than replan_threshold (spec 08)."""
        reason, self._replan = self._replan, None
        if self.id in self.traffic.bumped:              # a higher-priority mover took my planned slot
            self.traffic.bumped.discard(self.id)
            self._book_ahead()
        if reason is None or not self.path:
            return
        pen, target = self.cfg["congestion_edge_penalty"], self.path[-1]
        if reason == "DEADLOCK":                        # after a back-off: plan and book again from here
            self.stats["replans"] += 1
            return self._route_to(target, reason)
        cur = [self.node] + self.path
        new, _ = self.world.route(self.node, target, self.congested, pen)
        if not new or new == cur:
            return
        if self.world.path_cost(cur, self.congested, pen) > (1 + self.cfg["replan_threshold"]) * self.world.path_cost(
                new, self.congested, pen):
            self.stats["replans"] += 1
            self._route_to(target, reason)

    def _flow_speed(self, u: str, v: str) -> float:
        """Starling rule: in a wide aisle, do not run into a slower mover ahead on the same edge. Only the
        k nearest movers' intents count (topological neighbours)."""
        tr, now = self.traffic, self.clock.now()
        if tr.capacity(v) is None or v in self.world.narrow or not self.intents:
            return self.speed
        x, y = self.world.xy[u]
        near = sorted((w for w in self.intents.values() if w.from_node in self.world.xy),
                      key=lambda w: (math.dist((x, y), self.world.xy[w.from_node]), w.worker_id))
        speed = self.speed
        for w in near[:int(self.cfg["movement_neighbors_k"])]:
            if w.from_node == u and w.next_nodes[:1] == [v] and w.speed_mps > 0 \
                    and now < w.sim_time + self.world.edge_len(u, v) / w.speed_mps:
                speed = min(speed, w.speed_mps)
        if speed < self.speed:
            self.stats["flow_matched"] += 1
        return speed

    def _gate(self, nxt: str) -> bool:
        """Start the edge to nxt only if the reservation table admits me (hard rule, invariant 5)."""
        tr, now, prio = self.traffic, self.clock.now(), self._prio()
        edge_t = self.world.edge_len(self.node, nxt) / self.speed
        need = [n for n in (self.node, nxt) if tr.capacity(n) is not None and not tr.holds_node(self.id, n)]
        for n in need:
            ok, holders = tr.can_enter(self.id, n, now, edge_t, prio)
            if not ok:
                self._blocked_at(n, holders)
                return False
        stay = 2 * edge_t + self._dwell_at(nxt)
        for n in need:
            tr.enter(self.id, n, now + stay)
        tr.leave_pocket(self.id)
        tr.stop_waiting(self.id)
        self._wait_since, self._refreshed, self._escalated = None, False, False
        self._on_edge = True
        self._edge_speed = self._flow_speed(self.node, nxt)
        prio_label = self.task.priority if self.task is not None else Priority.NORMAL
        self.send(Event.MOVEMENT_INTENT, MovementIntent(worker_id=self.id, from_node=self.node, next_nodes=self.path[:3],
                                                        speed_mps=self._edge_speed, priority=prio_label, sim_time=now),
                  correlation_id=self.id)
        return True

    def _blocked_at(self, node: str, holders: list[str]) -> None:
        """Waiting for a full aisle: liveness (refresh, escalate) and deadlock detection (spec 08)."""
        tr, now, cfg = self.traffic, self.clock.now(), self.cfg
        since = tr.wait(self.id, node, now, self._prio())
        self._wait_since = since
        self.stats["gate_wait_ticks"] += 1
        cycle = tr.find_cycle(self.id)
        if cycle:
            self._resolve_deadlock(cycle)
            return
        waited = now - since
        target = self.path[-1] if self.path else None
        if waited >= cfg["movement_refresh_s"] and not self._refreshed:
            self._refreshed = True                          # fresh data: re-book, or take a clearly better route
            self.stats["refreshes"] += 1
            waits = self._book_ahead()
            if node != target and node != self.node and target is not None:
                pen = cfg["congestion_edge_penalty"]
                alt, _ = self.world.route(self.node, target, self.congested, pen, avoid=(node,))
                cur_s = self.world.path_terms([self.node] + self.path)[0] / self.speed + waits
                if alt and self.world.path_terms(alt)[0] / self.speed < cur_s:
                    self._route_to(target, "CONFLICT", avoid=(node,))
                    self._refreshed = True
        if waited >= cfg["stop_escalate_s"] and not self._escalated:
            self._escalated = True
            self.stats["escalations"] += 1
            self._alert_n += 1
            self.send(Event.MOVEMENT_ALERT, MovementAlert(alert_id=f"STP-{self.id}-{self._alert_n:05d}", node=node,
                                                          worker_ids=[self.id] + holders, kind="STOPPED",
                                                          severity=Severity.WARNING))
            if node != target and node != self.node and target is not None:
                alt, _ = self.world.route(self.node, target, self.congested, cfg["congestion_edge_penalty"], avoid=(node,))
                if alt:
                    self._route_to(target, "CONFLICT", avoid=(node,))
                    self._refreshed = self._escalated = True

    def _resolve_deadlock(self, cycle: list[str]) -> None:
        """The lowest-priority mover of the cycle that has a free passing node backs off into it. Every member
        sees the same cycle; only that mover acts."""
        tr = self.traffic
        able = [m for m in cycle if m in tr.at and m in tr.waiting and tr.pocket_free(tr.at[m][0])]
        if not able:
            self.stats["deadlock_unresolved"] += 1
            return
        victim = max(able, key=lambda m: tr.waiting[m][2])
        if victim != self.id:
            return
        ranked = sorted(cycle, key=lambda m: tr.waiting[m][2] if m in tr.waiting else ())
        aisle, now = self.node, self.clock.now()
        tr.to_pocket(self.id, aisle)
        self._backoff_until = now + self.cfg["deadlock_backoff_s"]
        self._replan = "DEADLOCK"
        self._wait_since, self._refreshed, self._escalated = None, False, False
        self.stats["deadlock_backoffs"] += 1
        self._alert_n += 1
        others = sorted(m for m in cycle if m != self.id)
        self.send(Event.DEADLOCK_RESOLVED, MovementAlert(alert_id=f"DLK-{self.id}-{self._alert_n:05d}", node=aisle,
                                                         worker_ids=[self.id] + others, kind="BACKOFF",
                                                         severity=Severity.WARNING))
        self.decision(DecisionType.REROUTE, self.task.task_id if self.task else self.id, self.world.passing[aisle],
                      f"deadlock with {', '.join(others)}: lowest priority, backed off into {self.world.passing[aisle]}",
                      options=[OptionScore(option=m, cost_s=0.0, terms={"priority_rank": float(i)})
                               for i, m in enumerate(ranked)])

    def _should_yield(self, nxt: str) -> bool:
        """08 hook for 06 S1: wait once before entering a nearly full aisle, and report it."""
        now = self.clock.now()
        if now < self._yield_until:
            return True
        if nxt not in self.world.capacity or self._yielded_for == nxt or self.edge_progress > 0:
            return False
        if self.world.occupancy(nxt) < self.cfg["yield_occupancy"] or self.id in self.world.occupants[nxt]:
            return False
        self._yielded_for = nxt
        self._yield_until = now + self.cfg["yield_wait_s"]
        self._alert_n += 1
        self.send(Event.MOVEMENT_ALERT, MovementAlert(alert_id=f"YLD-{self.id}-{self._alert_n:05d}", node=nxt,
                                                      worker_ids=[self.id], kind="YIELD", severity=Severity.INFO))
        self.stats["yields"] += 1
        return True

    def _walk(self, dt: float) -> None:
        if self.clock.now() < self._backoff_until:      # in a passing node, letting a deadlocked mover through
            return
        time_left = dt
        moved = 0.0
        while time_left > 1e-9 and self.path:
            if not self._on_edge:                       # at a node: decisions happen only here
                self._maybe_replan()
                if not self.path:
                    break
                nxt = self.path[0]
                if nxt in self.world.blocked and nxt != (self.task.graph_node if self.task else None):
                    self._route_to(self.path[-1], "BLOCKED")   # re-plan around a block
                    if not self.path or self.path[0] == nxt:
                        break
                    continue
                if self._should_yield(nxt) or not self._gate(nxt):
                    break
            nxt = self.path[0]
            left = self.world.edge_len(self.node, nxt) - self.edge_progress
            reach = self._edge_speed * time_left
            if reach >= left:
                time_left -= left / self._edge_speed
                moved += left
                prev = self.node
                self.node, self.edge_progress, self._on_edge = nxt, 0.0, False
                self.path.pop(0)
                self.traffic.keep_only(self.id, {nxt})  # off the edge: the slot of the node I left is free
                self.world.enter(self.id, self.node)
                self._yielded_for = None
                self._edge_speed = self.speed
                if self.path and prev != nxt:
                    self._book_ahead()                  # rolling bookings for the next horizon
            else:
                self.edge_progress += reach
                moved += reach
                time_left = 0.0
        self.dist_m += moved
        if self.battery is not None:
            self.battery = max(0.0, self.battery - moved * self.cfg["battery_drain_per_m"])
        if not self.path:
            if self.phase == TRAVEL:
                self._arrive()
            else:
                self.phase = IDLE

    def _arrive(self) -> None:
        self.phase, self.status = PICK, WorkerStatus.IN_PROGRESS
        now = self.clock.now()
        if self._leg_from is not None:                     # measured leg time for learning (L2)
            self.send(Event.TASK_PROGRESS, TaskProgress(task_id=self.task.task_id, worker_id=self.id, phase="TRAVEL",
                                                        from_node=self._leg_from, duration_s=round(now - self._leg_t0, 3),
                                                        remaining_qty=self.task.quantity, position=self.node),
                      correlation_id=self.task.task_id)
            self._leg_from = None
        key = f"handle:{self.id}:{self.task.task_type.value}"
        base = self.est.predict(key, self.task.estimated_duration_s)
        self.pick_s = max(1.0, self.task.estimated_duration_s * (1 + self.rng.uniform(-self.pick_noise, self.pick_noise)))
        self._pick_t0 = now
        self._predicted_pick = base
        self._started()
        self.publish_status()

    def _started(self) -> None:
        self.send(Event.TASK_PROGRESS, TaskProgress(task_id=self.task.task_id, worker_id=self.id, phase="STARTED",
                                                    remaining_qty=self.task.quantity, position=self.node),
                  correlation_id=self.task.task_id)

    def _pick(self, dt: float) -> None:
        self.pick_s -= dt
        if self.pick_s > 0:
            return
        t = self.task
        if t.task_id in self.done_locally:
            return self._finish()
        row = self.ledger.task(t.task_id) if self.ledger.available else None
        remaining = row["remaining_qty"] if row else t.quantity
        missing = 0
        if t.task_type == TaskType.PICKING and t.sku:
            missing = min(remaining, self.world.shortage.get((t.sku, t.location_id), 0))
        found = remaining - missing
        key = f"{self.id}-{t.task_id}-{self.reservation}"
        try:
            if found > 0:
                self.ledger.confirm_line(t.task_id, self.id, found, self.clock.now(), key=f"{key}-L")
            if missing > 0:
                self.ledger.report_short(t.task_id, self.id, missing, self.clock.now(), key=f"{key}-S")
                self.world.shortage[(t.sku, t.location_id)] -= missing
        except Rejected as exc:
            cur = self.ledger.task(t.task_id)
            if cur and cur["state"] == "ON_HOLD" and cur["assigned_worker"] == self.id:
                self.task_held = True                     # safety stop arrived before its message: wait
                self.pick_s = 1.0
                return
            if "NOT_IN_PROGRESS" in str(exc) and row and row["state"] in ("ACCEPTED", "RESERVED"):
                self.stats["start_resent"] += 1
                self._started()                       # STARTED may have been lost: say it again
                self.pick_s = 1.0
                return
            self.world.leave_all(self.id)
            return self._drop("REJECTED")
        except Conflict:
            self.pick_s = 1.0
            return
        except LedgerError:
            if found > 0:                             # DEGRADED: queue the fact, replay later
                self.facts.append(Fact(fact_type=FactType.LINE_PICKED, task_id=t.task_id, worker_id=self.id, line=1,
                                       quantity=found, sim_time=self.clock.now(), idempotency_key=f"{key}-L"))
            self.done_locally.add(t.task_id)
            self.stats["facts_queued"] += 1
        self.est.update(f"handle:{self.id}:{t.task_type.value}", self.clock.now() - self._pick_t0)
        if t.task_type.value in self.theta:
            self._set_theta(t.task_type.value, theta_after_work(self.theta[t.task_type.value], self.cfg["theta_learn"],
                                                                self.cfg["theta_min"]))
        self._finish()

    def _finish(self) -> None:
        t = self.task
        if t.task_id in self.done_locally and self.facts:
            return                                    # wait for the ledger before reporting completion
        self.send(Event.TASK_PROGRESS, TaskProgress(task_id=t.task_id, worker_id=self.id, phase="LINE_CONFIRMED", line=1,
                                                    qty_confirmed=t.quantity, remaining_qty=0, position=self.node),
                  correlation_id=t.order_id or t.task_id)
        self.done_locally.discard(t.task_id)
        self.confirming.pop(t.task_id, None)
        self.award_msg.pop(t.task_id, None)
        if self.batch:                                # next stop of the batch (already confirmed)
            self.task, self.reservation, self.owner_zone = self.batch.pop(0)
            self.status, self.zone = WorkerStatus.ASSIGNED, self.owner_zone
            self._since_renew = 0.0
            self._start_leg()
            self.publish_status()
            return
        self.batch_id = None
        if self.queued is not None:                   # look-ahead task: confirm it now (resent if too early)
            task, rsv, owner = self.queued
            self.queued = None
            self._take(task, rsv, owner)
            self.publish_status()
            return
        self.task, self.reservation, self.owner_zone = None, None, None
        self.status = WorkerStatus.AVAILABLE
        self.zone = self.base_zone()
        self._route_to(f"{self.zone}-HUB")
        self.phase = RETURN if self.path else IDLE
        self.publish_status()

    def _replay_facts(self) -> None:
        if not self.facts or not self.ledger.available:
            return
        for f in list(self.facts):
            res = self.ledger.report_fact(f)
            if not res.get("applied") and "NOT_IN_PROGRESS" in res.get("reason", "") and self.task \
                    and self.task.task_id == f.task_id:
                self._started()                       # the owner never saw STARTED (ledger was down): retry
                self.stats["facts_waiting"] += 1
                continue
            self.stats["facts_replayed" if res.get("applied") else "facts_rejected"] += 1
            self.facts.remove(f)
        if self.task is not None and self.phase == PICK and self.task.task_id in self.done_locally:
            self._finish()

    def _idle(self, dt: float) -> None:
        if self.rtype == ResourceType.AMR and self.battery is not None and self.battery < self.cfg["battery_opportunity_charge"]:
            hub = f"{self.home_zone}-HUB"
            if self.node == hub:
                self.phase, self.status = CHARGE, WorkerStatus.CHARGING
                self.publish_status()
            else:
                self._route_to(hub)
                self.phase = RETURN
            return
        for k in list(self.theta):
            self._set_theta(k, theta_after_idle(self.theta[k], self.cfg["theta_forget"], dt, self.cfg["theta_max"]))
        self._self_select(dt)

    def _set_theta(self, task_type: str, value: float) -> None:
        """Thresholds adapt online; large moves go to the online-change registry (L5)."""
        self.theta[task_type] = value
        if self.registry is not None and abs(value - self._theta_logged[task_type]) >= self.cfg["theta_audit_delta"]:
            self.registry.record(self.name, f"theta:{task_type}", round(self._theta_logged[task_type], 4), round(value, 4),
                                 self.clock.now(), "THRESHOLD")
            self._theta_logged[task_type] = value

    def _self_select(self, dt: float) -> None:
        """Response-threshold model (07 E): idle workers claim waiting low-priority work themselves.
        Stimulus, threshold and probability come from scoring.py (shared with the Zone Agent, A8)."""
        now = self.clock.now()
        for tid, (t, t0) in sorted(self.offers.items()):
            if t.owner_zone != self.base_zone():
                continue
            wait = now - t0
            theta = self.theta.get(t.task_type.value, 0.5)
            p = self_select_probability(wait, theta, dt, self.cfg["self_select_rate"])
            if self.rng.random() >= p:
                continue
            row = self.ledger.task(tid) if self.ledger.available else None
            if not row or row["state"] != "AVAILABLE":
                self.offers.pop(tid, None)
                continue
            try:
                rsv = self.ledger.reserve_task(tid, self.id, None, row["version"], now, actor=self.name)
            except (Rejected, Conflict, LedgerError):
                continue
            self.offers.pop(tid, None)
            s = stimulus(wait)
            self.decision(DecisionType.SELF_SELECT, tid, self.id, f"stimulus {s:.2f} vs threshold {theta:.2f}",
                          options=[OptionScore(option=self.id, cost_s=0.0,
                                               terms={"stimulus": round(s, 3), "theta": round(theta, 3),
                                                      "p": round(p, 4)})])
            self._take(t, rsv, t.owner_zone)
            return
