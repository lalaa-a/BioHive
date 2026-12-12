"""Resource Agent (component 26): one per human worker or AMR. The "individual forager".

Messages and ledger calls (rule 11: executor reports, owner writes):
  AWARD (resources/<R>/commands) ... confirm within the lease -> CONFIRM to the owner zone,
                                     or DECLINE (busy, battery, offline)
     queued=True ................... look-ahead task (07 A1): kept until the current task is done,
                                     then CONFIRMed (resent until the owner accepts it)
     batch_id ...................... pick batch (07 A2): every member is CONFIRMed at once and
                                     done in the award's sequence
     busy, but the ledger says my task was taken away (URGENT pre-emption, 07 G) -> drop it, take the new one
  travel ........................... congestion-aware route; enters/leaves aisles in the world;
                                     waits (yield_wait_s) before entering a nearly full aisle and says so
                                     with MOVEMENT_ALERT(kind=YIELD) (evidence for 06 S1)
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
        # movement slots (08): the aisles this mover holds (node -> expiry), and the slot it waits for
        self.slot_cap = ledger.slot_capacities() if cfg["movement_reservations"] else {}
        self.slot_until: dict[str, float] = {}
        self._slot_wait: Optional[tuple[str, float]] = None      # (node, waiting since)
        self._slot_look = 0.0                                    # when a long wait next looks for another way
        self._stuck_alerted = False                              # STOPPED sent for this wait
        self._slots_dirty = bool(self.slot_cap)                  # reconcile with the ledger at the next step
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

        self._patterns = [topics.resource_topic(self.id, "commands"), topics.ALL_ZONE_SIGNALS, topics.ALL_ZONE_TASKS,
                          topics.ALL_ZONE_ASSISTANCE, topics.ALL_SAFETY]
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
        if p.signal.value in ("CONGESTION", "AISLE_BLOCKED"):
            self.congested.add(p.aisle)
        else:
            self.congested.discard(p.aisle)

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
        self.slot_until, self._slot_wait = {}, None              # unrenewed, my slots lapse (slot_hold_s)
                                                                 # (leave_all also cleared my wait)
        self._slots_dirty = bool(self.slot_cap)

    def recover(self) -> None:
        super().recover()
        self._drop("RESTORED")
        self.status = WorkerStatus.AVAILABLE
        self.publish_status()

    def _drop(self, why: str, keep_zone: bool = False) -> None:
        self.stats[f"dropped_{why}"] += 1
        if self.task:
            self.confirming.pop(self.task.task_id, None)
        if why != "PREEMPTED":
            self.queued, self.batch, self.batch_id = None, [], None
            self.confirming.clear()
        self.task, self.reservation, self.owner_zone = None, None, None
        self.phase, self.path, self.status = IDLE, [], WorkerStatus.AVAILABLE
        if self.slot_cap and self.alive:                 # give up any wait and any slot reserved ahead
            self._end_wait(self.clock.now())
            self._left_for(self.node)
        if not keep_zone:
            self.zone = self.base_zone()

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
        self._sync_stops(dt)
        why = self.halt_reason()
        if why:
            if self.status != WorkerStatus.PAUSED:
                self._status_before_halt = self.status
                self.status = WorkerStatus.PAUSED
                self.stats["safety_halts"] += 1
                self.publish_status()
            self._renew(dt)                                 # keep my lease; an ON_HOLD lease is paused anyway
            self._hold_slots()                              # and the aisle I stand in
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
        self._hold_slots()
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
        self._route_to(self.task.graph_node)
        self.phase = TRAVEL
        self._leg_from, self._leg_t0 = self.node, self.clock.now()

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

    # ------------------------------------------------------------ movement slots (08)
    def _slot_ok(self, nxt: str) -> bool:
        """May I start towards `nxt`? A slot (an aisle) must be reserved first; while it is full I wait,
        and a cycle of waits (a deadlock) or a long wait makes me look for another way."""
        if nxt not in self.slot_cap:
            return True
        now = self.clock.now()
        if self.slot_until.get(nxt, -1.0) >= now:
            return True
        try:
            until = self.ledger.reserve_slot(nxt, self.id, now)
        except LedgerError:                              # degraded: sense the aisle myself, reconcile later
            self._slots_dirty = True
            return len(self.world.occupants[nxt] - {self.id}) < self.slot_cap[nxt]
        if until is not None:
            self.slot_until[nxt] = until
            self._end_wait(now, in_ledger=False)
            self.send(Event.MOVEMENT_INTENT, MovementIntent(
                worker_id=self.id, from_node=self.node, next_nodes=self.path[:3], speed_mps=self.speed,
                priority=self.task.priority if self.task else Priority.NORMAL, sim_time=now))
            return True
        if self._slot_wait is None or self._slot_wait[0] != nxt:
            self._end_wait(now)
            self._slot_wait = (nxt, now)
            self._slot_look = now + self.cfg["slot_wait_max_s"]
            self.world.waiting[nxt].add(self.id)
            self.stats["slot_waits"] += 1
            self._alert(nxt, [self.id], "CONFLICT", Severity.INFO)
        self._resolve_wait(nxt, now)
        return False

    def _resolve_wait(self, nxt: str, now: float) -> None:
        try:
            cycle = self.ledger.wait_cycle(self.id, now)
        except LedgerError:
            cycle = []
        if cycle and self.id == max(cycle):              # every mover in the cycle names the same one to give way
            target = self.path[-1]
            aside = self._step_aside(avoid=nxt, target=target)
            if aside is not None:
                self.stats["deadlocks_resolved"] += 1
                self._alert(nxt, sorted(cycle), "DEADLOCK", Severity.WARNING)
                rest, _ = self.world.route(aside, target)
                self._replan([aside] + rest[1:], "DEADLOCK")
                self._alert(aside, sorted(cycle), "DEADLOCK", Severity.INFO, event=Event.DEADLOCK_RESOLVED)
                return
            if not self._stuck_alerted:                  # no room to give way: say so once, then try another route
                self._stuck_alerted = True
                self._alert(nxt, sorted(cycle), "STOPPED", Severity.WARNING)
        if now >= self._slot_look:
            other = self.world.route_avoiding(self.node, self.path[-1], nxt)
            if other:
                self._replan(other[1:], "CONFLICT")
            else:
                self._slot_look = now + self.cfg["slot_wait_max_s"]     # no other way: wait, look again later

    def _end_wait(self, now: float, in_ledger: bool = True) -> None:
        """Stop waiting; `in_ledger` also removes the recorded wait (a granted reservation already did)."""
        if self._slot_wait is None:
            return
        self.stats["slot_wait_s"] += now - self._slot_wait[1]
        self.world.waiting[self._slot_wait[0]].discard(self.id)
        self._slot_wait, self._stuck_alerted = None, False
        if in_ledger:
            try:
                self.ledger.clear_wait(self.id)
            except LedgerError:
                self._slots_dirty = True                 # the wait goes stale in the ledger by itself

    def _step_aside(self, avoid: str, target: str) -> Optional[str]:
        """A neighbour to make way into, from which `target` can still be reached: a place that needs no
        slot first, else an aisle with room."""
        options = sorted((n for n in self.world.g.successors(self.node) if n != avoid and n not in self.world.blocked
                          and (n == target or len(self.world.route(n, target)[0]) > 1)),
                         key=lambda n: (n in self.slot_cap, self.world.edge_len(self.node, n), n))
        now = self.clock.now()
        for n in options:
            if n not in self.slot_cap:
                return n
            try:
                until = self.ledger.reserve_slot(n, self.id, now)
            except LedgerError:
                return None
            if until is not None:
                self.slot_until[n] = until
                return n
        return None

    def _replan(self, path: list[str], reason: str) -> None:
        now = self.clock.now()
        self._end_wait(now)
        self.path, self.edge_progress = path, 0.0
        self._left_for(self.node, keep_ahead=path[:1])
        dist = sum(self.world.edge_len(u, v) for u, v in zip([self.node] + path, path))
        self.send(Event.ROUTE_UPDATE, RouteUpdate(
            worker_id=self.id, task_id=self.task.task_id if self.task else None, path=[self.node] + path,
            distance_m=round(dist, 2), time_s=round(dist / self.speed, 2) if self.speed else 0.0, cost=round(dist, 2),
            reason=reason))

    def _left_for(self, here: str, keep_ahead: list[str] = ()) -> None:
        """Arrived at (or re-planned from) `here`: release every slot but this one and one reserved ahead."""
        keep = {here, *keep_ahead}
        gone = [n for n in self.slot_until if n not in keep]
        if not gone and self._slot_wait is None:
            return
        for n in gone:
            self.slot_until.pop(n)
        try:
            self.ledger.release_slots(self.id, self.clock.now(), keep=[n for n in keep if n in self.slot_until])
        except LedgerError:
            self._slots_dirty = True

    def _hold_slots(self) -> None:
        """Renew the slots I hold before they lapse; after an outage or a restart, make the ledger match
        where I stand."""
        if not self.slot_cap:
            return
        now = self.clock.now()
        if self._slot_wait is not None and (self.path[:1] != [self._slot_wait[0]] or self.phase not in (TRAVEL, RETURN)):
            self._end_wait(now)                          # new task, dropped task or new route: no longer waiting
        end = self.path[-1] if self.path and self.phase == TRAVEL else None
        if end in self.slot_cap:
            self.world.heading[self.id] = end            # sensed by the cost model, as occupancy is (08)
        else:
            self.world.heading.pop(self.id, None)
        try:
            if self._slots_dirty:
                # keep where I stand, and the slot I am already on my way into; nothing else
                keep = [n for n in [self.node] + (self.path[:1] if self.edge_progress > 0 else []) if n in self.slot_cap]
                self.ledger.release_slots(self.id, now, keep=keep)
                self.slot_until = {n: self.ledger.reserve_slot(n, self.id, now, force=True) for n in keep}
                self._slots_dirty = False
                return
            if any(n != self.node and self.path[:1] != [n] for n in self.slot_until):
                self._left_for(self.node, keep_ahead=self.path[:1])     # route changed: let go of the old slot
            for n, until in list(self.slot_until.items()):
                if until - now < self.cfg["slot_hold_s"] / 2:
                    self.slot_until[n] = self.ledger.reserve_slot(n, self.id, now, force=True)
        except LedgerError:
            self._slots_dirty = True

    def _alert(self, node: str, workers: list[str], kind: str, severity: Severity, event: Event = Event.MOVEMENT_ALERT) -> None:
        self._alert_n += 1
        self.send(event, MovementAlert(alert_id=f"MOV-{self.id}-{self._alert_n:05d}", node=node, worker_ids=workers,
                                       kind=kind, severity=severity))

    def _route_to(self, target: str) -> None:
        path, _ = self.world.route(self.node, target, self.congested, self.cfg["congestion_edge_penalty"])
        self.path, self.edge_progress = path[1:], 0.0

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
        dist = self.speed * dt
        moved = 0.0
        while dist > 0 and self.path:
            nxt = self.path[0]
            if nxt in self.world.blocked and nxt != (self.task.graph_node if self.task else None):
                self._route_to(self.path[-1])            # re-plan around a block
                if not self.path or self.path[0] == nxt:
                    break
                continue
            if self._should_yield(nxt):
                break
            if self.edge_progress == 0 and not self._slot_ok(nxt):
                break                                    # the next aisle is full: wait at its entrance
            left = self.world.edge_len(self.node, nxt) - self.edge_progress
            if dist >= left:
                dist -= left
                moved += left
                self.node, self.edge_progress = nxt, 0.0
                self.path.pop(0)
                self.world.enter(self.id, self.node)
                self._yielded_for = None
                self._left_for(self.node)
            else:
                self.edge_progress += dist
                moved += dist
                dist = 0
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
