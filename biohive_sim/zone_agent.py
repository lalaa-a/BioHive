"""Autonomous Zone Agent (component 05) with its Signalling (06), Allocation (07) and a simple
congestion-aware routing view (08). Built on the Agent Runtime (25).

Each tick (spec §5/25 loop):
  perceive   the runtime drains the inbox: beliefs about resources (WORKER_STATUS), neighbours
             (forecast:<zone>, hb:<agent>), signals; owned tasks are READ from the ledger (authority)
  predict    zone load now / 60 s / 300 s: fluid queue over seasonal or EWMA arrivals (L3);
             the v2.0 linear formula is kept alongside for the forecast-error comparison
  signal     SignalEngine: fields from three evidence kinds, hysteresis + dwell, quorum, refresh,
             LOW_STOCK, relevance of neighbour signals
  decide     L0: batches (A2), then the lowest-cost eligible local worker, idle or free within
                 lookahead_s (A1); URGENT may pre-empt not-started LOW / NORMAL work (Z3)
             L1: advertise when late (bandit-chosen margin, A4), spiking or overloaded (Z1), only
                 if neighbours are expected to help (A3); bid unless overloaded (Z1); close windows;
                 offer pre-emptive loans before a forecast wave (L6)
             L2: escalate after max hops; on ARBITRATION_DECISION keep or re-advertise (Z2)
  commit     Ledger commands (CAS); AWARD / BID_LOST / TASK_COMPLETED messages
  record     DECISION_RECORD for every decision, outcomes filled in later (R4)
Execution (rule 11): resources report (CONFIRM, TASK_PROGRESS), only the owner writes state.
Resilience: AUTONOMOUS when the coordinator is silent; DEGRADED when the ledger is down;
CUSTODY of a silent neighbour's waiting tasks after custody_timeout_s; snapshots every
snapshot_s, restored on recovery and reconciled with the ledger (R3).

Flags: allocate=False makes it execution-only (central baselines); cooperation=False is B3.
"""
from __future__ import annotations

import math
import random
import zlib
from typing import Optional

from biohive_contracts import (
    AgentMode, AutonomyLevel, Config, DecisionType, Event, PRIORITY_WEIGHT, Priority, SELF_SELECT_TYPES,
    ZoneId, batch_cost_seconds, cost_seconds, topics, zones_within,
)
from biohive_contracts.models import (
    ArbitrationDecision, AssistanceOffer, AssistanceRequest, Award, Confirm, Decline, Escalated, ForecastUpdate,
    OptionScore, PickedLine, PriorityUpdate, RemovedOption, TaskAccepted, TaskCompleted, TaskProgress,
    WorkerStatusMsg, ZoneModeChanged, ZoneStatus,
)
from biohive_core.ledger import Conflict, Ledger, LedgerError, Rejected

from .allocation import components, eligible, form_batches, lookahead_ok, route_length, sequence, speed_of
from .contract_net import TOP_OPTIONS, ContractNet, option_scores
from .learning import ArrivalForecast, ChangeRegistry, EpsilonGreedy, EstimatorStore, queue_forecast
from .runtime import Agent
from .services import task_created_from_row
from .signalling import SignalEngine
from .world import World

WAITING = ("AVAILABLE", "ADVERTISED", "BIDDING")
ACTIVE = ("RESERVED", "ACCEPTED", "IN_PROGRESS", "ON_HOLD")
SELF_SELECT = {x.value for x in SELF_SELECT_TYPES}


class ZoneAgent(Agent):
    def __init__(self, zone: str, ledger: Ledger, bus, clock, cfg: Config, world: World, est: EstimatorStore,
                 cooperation: bool = True, allocate: bool = True, decision_sink=None, outcome_sink=None,
                 seed: int = 0, registry: Optional[ChangeRegistry] = None):
        super().__init__(f"zone-agent-{zone}", bus, clock, cfg, decision_sink)
        self.zone = ZoneId(zone)
        self.ledger, self.world, self.est = ledger, world, est
        self.cooperation, self.allocate = cooperation, allocate
        self.outcome_sink = outcome_sink
        self.registry = registry or ChangeRegistry()
        self.rng = random.Random(seed * 7919 + zlib.crc32(self.name.encode()))
        self.workers: dict[str, WorkerStatusMsg] = {}
        self.seen: dict[str, float] = {}
        self.awarded: dict[str, float] = {}             # worker -> time I sent an AWARD (until status catches up)
        self.exclude: dict[str, dict[str, float]] = {}  # task -> worker -> excluded until (A7)
        self.signals = SignalEngine(self)
        self.cnet = ContractNet(self)
        self.custody: dict[str, set[str]] = {}
        self.escalated: dict[str, float] = {}           # task -> when escalated
        self.gain_skipped: set[str] = set()             # tasks whose advertisement A3 suppressed (recorded once)
        self.urgent_orders: set[str] = set()
        self.preempted: dict[str, float] = {}           # worker -> last pre-emption (Z3 cooldown)
        self.predicted: dict[str, float] = {}           # task -> raw predicted finish (learns the ETA overhead)
        self.arrivals = ArrivalForecast(cfg["forecast_bin_s"], cfg["season_max_period_s"], cfg["season_min_corr"],
                                        cfg["forecast_alpha"])
        self._since_status = math.inf
        self._since_forecast_row = math.inf
        self._since_loan = 0.0
        self._status_due = False
        self._last_status_load: Optional[float] = None
        self._cache: list[dict] = []
        self.load_now = self.load_60 = self.load_300 = 0.0
        self.load_60_linear = 0.0
        self.backlog_peak_s = 0.0
        self.load_samples: list[float] = []
        self.forecast_log: list[tuple[float, float, float, float]] = []   # (t, load_now, load_60, load_60 linear)
        # online advertise-margin bandit (A4)
        self.bandit = EpsilonGreedy(list(cfg["advertise_margins_bandit"]), cfg["bandit_epsilon"], self.rng)
        self.margin = float(cfg["advertise_margin_s"])
        self._bandit_t0 = 0.0
        self.period_msgs = self.period_done = self.period_ontime = 0
        if cfg["bandit_enabled"] and allocate and cooperation:
            self._set_margin(self.bandit.choose(), "BANDIT")
        self.beliefs.set("param:advertise_margin_s", self.margin, "bandit" if cfg["bandit_enabled"] else "config",
                         half_life_s=1e9)
        # pre-emptive loans (L6)
        self.offers: dict[str, dict] = {}               # my open offers: offer id -> {to, worker, t}
        self.loans_out: dict[str, dict] = {}            # loan id -> {to, worker, since}
        self._offer_n = 0

        me = self.zone.value
        self._patterns = [topics.ALL_RESOURCE_STATUS, topics.ALL_RESOURCE_PROGRESS, topics.ALL_RESOURCE_COMMANDS,
                          topics.zone_topic(me, "advertisements"), topics.zone_topic(me, "bids"),
                          topics.zone_topic(me, "tasks"), topics.zone_topic(me, "assistance"), topics.ALL_ZONE_FORECAST,
                          topics.ALL_ZONE_SIGNALS, topics.ALL_HEARTBEATS, topics.GLOBAL_PRIORITIES,
                          topics.GLOBAL_ARBITRATION, topics.MOVEMENT_ALERTS]
        for p in self._patterns:
            self.listen(p)
        self.on(Event.WORKER_STATUS, self._on_worker)
        self.on(Event.WORKER_OFFLINE, self._on_worker_offline)
        self.on(Event.RESOURCE_HEARTBEAT, lambda e, p: self.seen.__setitem__(p.worker_id, self.clock.now()))
        self.on(Event.TASK_PROGRESS, self._on_progress)
        self.on(Event.TASK_ADVERTISEMENT, self.cnet.on_advertisement)
        self.on(Event.TASK_BID, self.cnet.on_bid)
        self.on(Event.AWARD, self.cnet.on_award_seen)
        self.on(Event.CONFIRM, self._on_confirm)
        self.on(Event.DECLINE, self._on_decline)
        self.on(Event.BID_LOST, self.cnet.on_bid_lost)
        self.on(Event.LEASE_EXPIRED, self._on_lease_expired)
        self.on(Event.TASK_CREATED, lambda e, p: self.arrivals.add_event() if p.owner_zone == self.zone else None)
        self.on(Event.FORECAST_UPDATE, self._on_forecast)
        self.on(Event.AGENT_HEARTBEAT, lambda e, p: self.beliefs.set(f"hb:{p.agent_id}", self.clock.now(), e.sender,
                                                                    half_life_s=1e9))
        self.on(Event.PRIORITY_UPDATE, self._on_priority)
        self.on(Event.ARBITRATION_DECISION, self._on_arbitration)
        self.on(Event.ASSISTANCE_OFFER, self._on_assistance_offer)
        self.on(Event.ASSISTANCE_REQUEST, self._on_assistance_reply)
        self.on(Event.MOVEMENT_ALERT, self.signals.on_movement_alert)
        for ev in (Event.CONGESTION, Event.CONGESTION_CLEARED, Event.AISLE_BLOCKED, Event.WORKLOAD_SPIKE,
                   Event.WORKLOAD_NORMAL):
            self.on(ev, self.signals.on_signal)

    # ================================================================ perception
    def _on_worker(self, env, p: WorkerStatusMsg) -> None:
        self.workers[p.worker_id] = p
        self.seen[p.worker_id] = self.clock.now()
        self.beliefs.set(f"worker:{p.worker_id}", p.status.value, env.sender)
        if p.active_task_id or p.status.value != "AVAILABLE":
            self.awarded.pop(p.worker_id, None)

    def _on_worker_offline(self, env, p: WorkerStatusMsg) -> None:
        self.workers[p.worker_id] = p
        self.beliefs.set(f"worker:{p.worker_id}", p.status.value, env.sender)
        if not self._ledger_ok():
            return
        for t in self._owned():
            if t["assigned_worker"] == p.worker_id and t["state"] in ("RESERVED", "ACCEPTED", "IN_PROGRESS"):
                try:
                    self.ledger.release(t["task_id"], self.zone.value, self.clock.now(), "WORKER_OFFLINE", reassign=True)
                    self.exclude_worker(t["task_id"], p.worker_id, math.inf)
                except (Rejected, Conflict):
                    pass

    def _on_lease_expired(self, env, p) -> None:
        if p.owner_zone == self.zone and p.worker_id:
            self.exclude_worker(p.task_id, p.worker_id, math.inf)   # never re-award to a silent worker
            self.awarded.pop(p.worker_id, None)

    def _on_forecast(self, env, p: ForecastUpdate) -> None:
        if p.zone != self.zone:
            self.beliefs.set(f"forecast:{p.zone.value}", p.model_dump(mode="json"), env.sender,
                             half_life_s=self.cfg["zone_load_horizon_s"] / 10)

    def forecast_of(self, zone: str) -> Optional[dict]:
        return self.beliefs.get(f"forecast:{zone}")

    def neighbour_overloaded(self, zone: str) -> bool:
        f = self.forecast_of(zone)
        return bool(f) and f["load_60s"] >= self.cfg["workload_spike"]

    def overloaded_reason(self) -> Optional[str]:
        """Z1: a zone this busy does not take on neighbours' work."""
        if self.signals.spike is not None:
            return "WORKLOAD_SPIKE active"
        if self.load_60 >= self.cfg["workload_spike"]:
            return f"load_60 {self.load_60:.2f} >= workload_spike {self.cfg['workload_spike']}"
        if self.load_now > self.cfg["zone_load_max"]:
            return f"load {self.load_now:.2f} > zone_load_max {self.cfg['zone_load_max']}"
        return None

    def congested(self, for_bid: bool = False) -> set[str]:
        return self.signals.congested(for_bid)

    def _ledger_ok(self) -> bool:
        return self.ledger.available

    def _owned(self) -> list[dict]:
        if self._ledger_ok():
            self._cache = self.ledger.owned_tasks(self.zone.value)
            self._stops = self.ledger.active_stops()
        return self._cache

    def stopped(self, t: dict) -> Optional[str]:
        """Key of an active safety stop covering this task's place (16), read from the ledger each tick.
        The ledger refuses such a reservation anyway; skipping it here avoids futile work and bids."""
        node = t["graph_node"]
        for s in getattr(self, "_stops", ()):
            if self.ledger.stop_covers(s, zone=self.world.zone_of.get(node, t["owner_zone"]), node=node):
                return s["stop_key"]
        return None

    def local_workers(self) -> list[WorkerStatusMsg]:
        return [w for _, w in sorted(self.workers.items()) if w.zone == self.zone and w.status.value != "OFFLINE"]

    # ---------------------------------------------------------------- exclusions (A7)
    def exclude_worker(self, task_id: str, worker_id: str, until: float) -> None:
        cur = self.exclude.setdefault(task_id, {})
        cur[worker_id] = max(until, cur.get(worker_id, -math.inf))

    def excluded(self, task_id: str) -> set[str]:
        now = self.clock.now()
        return {w for w, u in self.exclude.get(task_id, {}).items() if u > now}

    def _tidy_exclusions(self, tasks: list[dict]) -> None:
        live = {t["task_id"] for t in tasks}
        now = self.clock.now()
        self.exclude = {t: {w: u for w, u in ws.items() if u > now} for t, ws in self.exclude.items() if t in live}
        self.exclude = {t: ws for t, ws in self.exclude.items() if ws}
        self.gain_skipped &= {t["task_id"] for t in tasks if t["state"] == "AVAILABLE"}
        self.escalated = {t: s for t, s in self.escalated.items() if t in live}
        self.predicted = {t: s for t, s in self.predicted.items() if t in live}

    # ---------------------------------------------------------------- learned means (L2, Z5)
    def travel_mean(self) -> float:
        return self.est.predict(f"travel:{self.zone.value}", self.cfg["avg_travel_default_s"], self.cfg["est_min_n"])

    def effort_s(self, t: Optional[dict] = None) -> float:
        handle = t["est_duration_s"] if t else self.cfg["handle_default_s"]
        return handle + self.travel_mean()

    def _overhead_key(self, task_id: str) -> str:
        """Learned overhead per zone, kept apart for tasks in a narrow aisle: one mover at a time there (08)
        makes their waits much longer than in the zone's wide aisles."""
        t = self.ledger.task(task_id)
        narrow = t is not None and t["graph_node"] in self.world.narrow
        return f"overhead:{self.zone.value}" + (":narrow" if narrow else "")

    def eta(self, task_id: str, raw_finish: float) -> float:
        """Predicted finish = cost-model finish + learned overhead of this zone (L1/L2)."""
        self.predicted[task_id] = raw_finish
        return raw_finish + self.est.predict(self._overhead_key(task_id), 0.0, self.cfg["eta_overhead_min_n"])

    def remaining_s(self, w: WorkerStatusMsg) -> float:
        return w.queue_s if w.queue_s > 0 else w.load * self.cfg["zone_load_horizon_s"]

    # ================================================================ tick
    def step(self, dt: float) -> None:
        now = self.clock.now()
        self.cnet.prune(now)
        stale = self.cfg["lease_reserved_s"] + 2
        self.awarded = {w: t for w, t in self.awarded.items() if now - t <= stale}
        self._update_mode()
        if self.mode == AgentMode.DEGRADED:
            self._publish_status(dt)
            return
        tasks = self._owned()
        self._tidy_exclusions(tasks)
        self._reconcile(tasks)
        self.signals.sense(dt)
        self.signals.stock(dt)
        self._predict(tasks, dt)
        self._custody()
        self._bandit_step()
        if self.allocate:
            self.cnet.close_windows()
            self._allocate(self._owned())
            self._loans(dt)
        self._publish_status(dt)
        self.load_samples.append(self.load_now)

    def _update_mode(self) -> None:
        now = self.clock.now()
        if not self._ledger_ok():
            return self.set_mode(AgentMode.DEGRADED, "LEDGER_UNAVAILABLE")
        coord_age = now - self.beliefs.get("hb:global-coordinator", now)
        if self.custody:
            return self.set_mode(AgentMode.CUSTODY, "HOLDING_NEIGHBOUR_TASKS")
        if coord_age > self.cfg["heartbeat_s"] * self.cfg["offline_after_missed"]:
            return self.set_mode(AgentMode.AUTONOMOUS, "COORDINATOR_SILENT")
        self.set_mode(AgentMode.NORMAL, "OK")

    def on_mode_change(self, old, new, reason) -> None:
        self.send(Event.ZONE_MODE_CHANGED, ZoneModeChanged(zone=self.zone, mode=new, previous=old, reason=reason,
                                                           sim_time=self.clock.now()))
        self._status_due = True                        # Z4: publish status at once on a mode change

    def on_heartbeat(self) -> None:
        self.heartbeat(zone=self.zone, queue_depth=len(self.cnet.open_ads))

    # ================================================================ crash, snapshot, recovery (R3, Z6)
    def on_crash(self) -> None:
        """A restarted process remembers nothing but what is in its snapshot and the ledger."""
        self.workers.clear()
        self.seen.clear()
        self.awarded.clear()
        self.exclude.clear()
        self.escalated.clear()
        self.gain_skipped.clear()
        self.offers.clear()
        self.beliefs.clear()
        self.signals.reset()
        self.cnet.open_ads.clear()
        self.cnet.my_holds.clear()

    def snapshot_queues(self) -> dict:
        return {"signals": self.signals.dump(), "cnet": self.cnet.dump(),
                "exclude": {t: dict(ws) for t, ws in self.exclude.items()},
                "escalated": dict(self.escalated), "custody": {z: sorted(s) for z, s in self.custody.items()},
                "workers": {w: m.model_dump(mode="json") for w, m in self.workers.items()},
                "seen": dict(self.seen), "bandit": self.bandit.state(), "margin": self.margin,
                "loans_out": self.loans_out, "preempted": self.preempted}

    def restore_queues(self, q: dict) -> None:
        self.signals.load(q.get("signals", {}))
        self.cnet.load(q.get("cnet", {}))
        self.exclude = {t: {w: float(u) for w, u in ws.items()} for t, ws in q.get("exclude", {}).items()}
        self.escalated = {t: float(s) for t, s in q.get("escalated", {}).items()}
        self.custody = {z: set(ids) for z, ids in q.get("custody", {}).items()}
        self.workers = {w: WorkerStatusMsg.model_validate(m) for w, m in q.get("workers", {}).items()}
        self.seen = {w: float(s) for w, s in q.get("seen", {}).items()}
        self.bandit.load_state(q.get("bandit", {}))
        self.margin = float(q.get("margin", self.margin))
        self.loans_out = dict(q.get("loans_out", {}))
        self.preempted = {w: float(s) for w, s in q.get("preempted", {}).items()}

    def on_recover(self) -> None:
        """Resynchronise: the database wins. Restored negotiations are closed, holds kept only if the
        ledger still has them, loans read back from the ledger; re-subscribing redelivers retained state."""
        self._status_due = True
        if hasattr(self.bus, "unsubscribe_owner"):
            self.bus.unsubscribe_owner(self.name)
            for p in self._patterns:
                self.listen(p)
        if not self._ledger_ok():
            return
        now = self.clock.now()
        self.cnet.open_ads.clear()
        self.awarded.clear()
        for t in self._owned():
            if t["state"] in ("ADVERTISED", "BIDDING"):
                try:
                    self.ledger.no_bids(t["task_id"], self.zone.value, now)
                except (Rejected, Conflict):
                    pass
        live_holds = {(r["worker_id"], r["task_id"]) for r in self.ledger.db.all(
            "SELECT worker_id, task_id FROM bid_holds WHERE zone_id = ? AND released = 0 AND until_sim > ?",
            (self.zone.value, now))}
        self.cnet.my_holds = {tid: v for tid, v in self.cnet.my_holds.items() if (v[0], tid) in live_holds}
        active = {r["loan_id"]: r for r in self.ledger.active_loans(from_zone=self.zone.value, preemptive=True)}
        self.loans_out = {lid: {"to": r["to_zone"], "worker": r["worker_id"], "since": r["starts_sim"]}
                          for lid, r in active.items()}

    # ================================================================ execution side (owner writes)
    def _on_confirm(self, env, p: Confirm) -> None:
        try:
            self.ledger.accept(p.task_id, p.reservation_id, p.worker_id, self.zone.value, self.clock.now())
            self.send(Event.TASK_ACCEPTED, TaskAccepted(task_id=p.task_id, owner_zone=self.zone, reservation_id=p.reservation_id,
                                                        worker_id=p.worker_id, accepted_sim=self.clock.now()),
                      correlation_id=p.task_id, causation_id=env.message_id)
        except (Rejected, Conflict, LedgerError):
            self.stats["confirm_refused"] += 1

    def _on_decline(self, env, p: Decline) -> None:
        self.exclude_worker(p.task_id, p.worker_id, self.clock.now() + self.cfg["exclude_decline_s"])
        self.awarded.pop(p.worker_id, None)
        try:
            self.ledger.decline(p.task_id, p.reservation_id, p.worker_id, self.zone.value, self.clock.now())
        except (Rejected, Conflict, LedgerError):
            return
        self.cnet.award_runner_up(p.task_id)

    def _on_progress(self, env, p: TaskProgress) -> None:
        t = self.ledger.task(p.task_id) if self._ledger_ok() else None
        if not t or t["owner_zone"] != self.zone.value:
            return
        if p.phase == "TRAVEL":                         # learn travel times (L2)
            if p.duration_s is not None and p.from_node and p.position and p.from_node != p.position:
                self.est.update(f"edge:{p.from_node}:{p.position}", p.duration_s)
                self.est.update(f"travel:{self.zone.value}", p.duration_s)
            return
        try:
            if p.phase == "STARTED" and t["state"] == "ACCEPTED":
                self.ledger.start(p.task_id, p.worker_id, self.zone.value, self.clock.now())
            elif p.phase == "LINE_CONFIRMED" and t["state"] == "IN_PROGRESS" and t["remaining_qty"] == 0:
                self._complete(t, causation_id=env.message_id)
        except (Rejected, Conflict, LedgerError):
            self.stats["progress_refused"] += 1

    def _complete(self, t: dict, causation_id: Optional[str] = None) -> None:
        now = self.clock.now()
        picked = t["picked_qty"]
        self.ledger.complete(t["task_id"], self.zone.value, now)
        dur = now - (self.ledger.db.scalar(
            "SELECT MIN(sim_time) FROM task_history WHERE task_id = ? AND to_state = 'ACCEPTED'", (t["task_id"],)) or now)
        self.send(Event.TASK_COMPLETED, TaskCompleted(
            task_id=t["task_id"], order_id=t["order_id"], worker_id=t["assigned_worker"], zone=self.zone,
            picked=[PickedLine(sku=t["sku"], quantity=picked)] if t["sku"] and t["task_type"] == "PICKING" else [],
            duration_s=max(0.0, dur)), correlation_id=t["order_id"] or t["task_id"], causation_id=causation_id)
        if t["task_type"] == "PICKING":
            self.signals.on_pick(t["sku"], picked)
        self.exclude.pop(t["task_id"], None)
        raw = self.predicted.pop(t["task_id"], None)
        if raw is not None:                              # learn what the cost model leaves out (accept delay, yields ...)
            self.est.update(self._overhead_key(t["task_id"]), now - raw)
        self.period_done += 1
        if t["deadline_sim"] is None or now <= t["deadline_sim"]:
            self.period_ontime += 1
        if self.outcome_sink:
            self.outcome_sink(t["task_id"], now)

    def _reconcile(self, tasks: list[dict]) -> None:
        """Robust to lost messages: finish tasks whose lines are all confirmed; tidy orphan negotiations."""
        for t in tasks:
            try:
                if t["state"] == "IN_PROGRESS" and t["remaining_qty"] == 0:
                    self._complete(t)
                elif t["state"] in ("ADVERTISED", "BIDDING") and t["task_id"] not in self.cnet.open_ads and self.allocate:
                    self.ledger.no_bids(t["task_id"], self.zone.value, self.clock.now())
            except (Rejected, Conflict, LedgerError):
                pass

    # ================================================================ prediction (10.1, L3)
    def _predict(self, tasks: list[dict], dt: float) -> None:
        now = self.clock.now()
        cfg = self.cfg
        self.arrivals.advance(dt)
        waiting = [t for t in tasks if t["state"] in WAITING]
        travel = self.travel_mean()
        work = sum(t["est_duration_s"] + travel for t in tasks)
        n = max(1, len(self.local_workers()))
        H = cfg["zone_load_horizon_s"]
        effort = (sum(t["est_duration_s"] for t in tasks) / len(tasks) if tasks else cfg["handle_default_s"]) + travel
        lam = self.arrivals.rate_per_s
        self.load_now = work / (n * H)
        # v2.0 reference formula, kept for comparison (forecast_mae_60_linear)
        self.load_60_linear = (work + lam * 60 * effort) / (n * H)
        load_300_linear = (work + lam * 300 * effort) / (n * H)
        backlog, norm = queue_forecast(work, self.arrivals.predict(H), effort, n, cfg["forecast_bin_s"], H)
        k60 = min(len(backlog), max(1, int(round(60 / cfg["forecast_bin_s"])))) - 1
        self.backlog_peak_s = max([work] + backlog)
        if cfg["forecast_model"] == "linear":
            self.load_60, self.load_300 = self.load_60_linear, load_300_linear
        else:
            self.load_60 = backlog[k60] / norm if backlog else self.load_now
            self.load_300 = self.backlog_peak_s / norm
        self.forecast_log.append((now, self.load_now, self.load_60, self.load_60_linear))
        self.beliefs.set("zone:load", round(self.load_now, 4), "forecast")
        self.signals.workload(self.load_now, len(waiting))

    def predicted_local_finish(self, t: dict, position: int) -> float:
        """When would this task finish if it waits for a local worker? Queue model, spec 07 C."""
        now = self.clock.now()
        ws = self.local_workers()
        n = max(1, len(ws))
        avg = self.effort_s(t)
        busy_left = sorted(max(0.0, self.remaining_s(w)) for w in ws) or [avg]
        first_free = busy_left[min(position, len(busy_left) - 1)] if position < n else busy_left[0] + (position // n) * avg
        return now + first_free + avg

    # ================================================================ online learning (A4, L5)
    def _set_margin(self, value: float, action: str) -> None:
        old, self.margin = self.margin, float(value)
        self.beliefs.set("param:advertise_margin_s", self.margin, "bandit", half_life_s=1e9)
        if old != self.margin or action == "RESET":
            self.registry.record(self.name, "advertise_margin_s", old, self.margin, self.clock.now(), action)

    def _bandit_step(self) -> None:
        cfg = self.cfg
        if not (cfg["bandit_enabled"] and self.allocate and self.cooperation):
            return
        now = self.clock.now()
        if now - self._bandit_t0 < cfg["bandit_period_s"]:
            return
        done = max(1, self.period_done)
        reward = self.period_ontime / done - cfg["bandit_msg_weight"] * self.period_msgs / done
        arm = self.margin
        if self.period_done or self.period_msgs:          # an idle period says nothing about the margin
            self.bandit.reward(arm, reward)
        new = self.bandit.choose()
        self.decision(DecisionType.ADAPT, "advertise_margin_s", f"{new:g}",
                      f"bandit: reward {reward:.3f} for {arm:g}s (on time {self.period_ontime}/{self.period_done}, "
                      f"{self.period_msgs} messages)",
                      options=[OptionScore(option=f"{a:g}", cost_s=-(self.bandit.value(a) if self.bandit.counts.get(a) else 0.0))
                               for a in self.bandit.arms],
                      beliefs=["param:advertise_margin_s"], level=AutonomyLevel.L1)
        self._set_margin(new, "BANDIT")
        self._bandit_t0 = now
        self.period_msgs = self.period_done = self.period_ontime = 0

    def reset_profile(self) -> None:
        """L5: forget everything learned online and go back to the configured values."""
        self.bandit.reset()
        self._set_margin(self.cfg["advertise_margin_s"], "RESET")
        self._bandit_t0 = self.clock.now()
        self.period_msgs = self.period_done = self.period_ontime = 0

    # ================================================================ allocation (07)
    def _candidates(self, t: dict, exclude: set[str], *, lookahead: bool = False,
                    for_bid: bool = False) -> tuple[list, list[RemovedOption]]:
        """Scored options, cheapest first: (cost, load, worker_id, status, components, terms, queued_behind).
        queued_behind is the live task a look-ahead candidate would queue behind (A1), else None."""
        now = self.clock.now()
        cfg = self.cfg
        stale = cfg["heartbeat_s"] * cfg["offline_after_missed"]
        excl = exclude | set(self.awarded) | self.cnet.held_workers()
        cands, removed = eligible(self.workers.values(), t, now, cfg, zone=self.zone.value, exclude=excl,
                                  seen=self.seen, stale_s=stale)
        H = cfg["zone_load_horizon_s"]
        effort = self.effort_s(t)
        cong = self.congested(for_bid)
        out = []
        for w in cands:
            c = components(w, t, self.world, self.est, cfg, cong, load=min(1.0, (self.remaining_s(w) + effort) / H))
            if c is None:
                removed.append(RemovedOption(option=w.worker_id, constraint="NO_ROUTE"))
                continue
            cost, terms = cost_seconds(c, cfg, now, t["deadline_sim"])
            out.append((cost, c.load, w.worker_id, w, c, terms, None))
        if lookahead and cfg["lookahead_s"] > 0:
            busy = {r.option: r for r in removed if r.constraint in ("STATUS_ASSIGNED", "STATUS_IN_PROGRESS")}
            for wid in sorted(busy):
                w = self.workers[wid]
                if lookahead_ok(w, t, now, cfg, stale_s=stale, seen=self.seen) is not None or wid in excl:
                    continue
                remaining = self.remaining_s(w)
                if remaining > cfg["lookahead_s"] or not w.active_task_id:
                    continue
                live = self.ledger.task(w.active_task_id)
                if not live or live["batch_id"] or live["state"] not in ("RESERVED", "ACCEPTED", "IN_PROGRESS") \
                        or live["assigned_worker"] != wid:
                    continue
                c = components(w, t, self.world, self.est, cfg, cong, from_node=live["graph_node"], t_queue=remaining,
                               load=min(1.0, (remaining + effort) / H))
                if c is None:
                    continue
                cost, terms = cost_seconds(c, cfg, now, t["deadline_sim"])
                out.append((cost, c.load, wid, w, c, terms, live["task_id"]))
                removed.remove(busy[wid])
        out.sort(key=lambda x: x[:3])
        return out, removed

    def _allocate(self, tasks: list[dict]) -> None:
        now = self.clock.now()
        cfg = self.cfg
        grace = cfg["self_select_grace_s"]
        waiting = [t for t in tasks if t["state"] == "AVAILABLE"
                   and not (t["task_type"] in SELF_SELECT and now - t["created_sim"] < grace)
                   and not self.stopped(t)]
        waiting.sort(key=lambda t: (-PRIORITY_WEIGHT[Priority(t["priority"])], t["deadline_sim"] or math.inf, t["task_id"]))
        # A backlog larger than the workforce is better served by batches than by one-deep queues:
        # then look-ahead is skipped and the next free worker takes a batch (A1 vs A2).
        n_pick = sum(t["task_type"] == "PICKING" and t["priority"] != Priority.URGENT.value for t in waiting)
        backlog = cfg["batching"] and n_pick > len(self.local_workers())
        if cfg["batching"]:
            waiting = self._assign_batches(waiting)
        ads = 0
        for pos, t in enumerate(waiting):
            look = not (backlog and t["task_type"] == "PICKING" and t["priority"] != Priority.URGENT.value)
            cands, removed = self._candidates(t, self.excluded(t["task_id"]), lookahead=look)
            urgent = t["priority"] == Priority.URGENT.value or t["order_id"] in self.urgent_orders
            if urgent and cfg["preemption"] and not any(c[6] is None for c in cands) and self._preempt_for(t, cands, removed):
                continue
            if cands and self._assign_local(t, cands, removed):
                continue
            if not self.cooperation:
                continue
            if t["hops"] >= cfg["max_hops"]:
                last = self.escalated.get(t["task_id"])
                if last is None or now - last >= cfg["escalate_retry_s"]:
                    self._escalate(t)
                continue
            if ads >= cfg["max_ads_per_tick"]:
                continue
            finish = self.predicted_local_finish(t, pos)
            late = t["deadline_sim"] is not None and finish > t["deadline_sim"] - self.margin
            # nobody local is merely busy: capability, battery or exclusions rule every local worker out
            no_capacity = not any(r.constraint.startswith("STATUS_") for r in removed)
            overloaded = self.load_now > cfg["zone_load_max"]
            spike = self.signals.spike is not None
            if not (late or spike or overloaded or no_capacity):
                continue
            why = ("NO_LOCAL_CAPACITY" if no_capacity else "PREDICTED_LATE" if late
                   else "WORKLOAD_SPIKE" if spike else "ZONE_OVERLOADED")
            targets = zones_within(self.zone, t["hops"] + 1)
            extra = ""
            if not no_capacity and cfg["advertise_gain_check"]:
                gain, p_any, detail = self.cnet.expected_gain(t, finish, targets)
                extra = f"; expected gain {gain:.0f}s, p(any bid) {p_any:.2f}"
                if p_any < cfg["advertise_min_p_bid"] or gain <= cfg["advertise_min_gain_s"]:
                    if t["task_id"] not in self.gain_skipped:
                        self.gain_skipped.add(t["task_id"])
                        self.stats["ads_suppressed"] += 1
                        self.decision(DecisionType.ADVERTISE, t["task_id"], None,
                                      f"{why} but not advertised{extra} (needs > {cfg['advertise_min_gain_s']:g}s, "
                                      f"p >= {cfg['advertise_min_p_bid']:g}): {detail}",
                                      beliefs=["zone:load"] + [f"forecast:{z.value}" for z in targets],
                                      level=AutonomyLevel.L1, predicted_finish=finish)
                    continue
            if self.cnet.advertise(t, finish, why, targets=targets, extra=extra):
                ads += 1

    def _assign_local(self, t: dict, cands: list, removed: list[RemovedOption]) -> bool:
        now = self.clock.now()
        options = option_scores([(c[2] + (f" (after {c[6]})" if c[6] else ""), c[0], c[5]) for c in cands[:TOP_OPTIONS]])
        for cost, _, wid, w, comp, terms, behind in cands:
            fresh = self.ledger.task(t["task_id"])
            if not fresh or fresh["state"] != "AVAILABLE":
                return False
            try:
                if behind:
                    rsv = self.ledger.reserve_next(t["task_id"], wid, self.zone.value, fresh["version"], now)
                else:
                    rsv = self.ledger.reserve_task(t["task_id"], wid, self.zone.value, fresh["version"], now)
            except Rejected:
                continue
            except Conflict:
                return False
            self._award(fresh, wid, rsv, None, w.zone, queued=bool(behind))
            why = "lowest cost eligible local worker" + (f", queued behind {behind} (look-ahead)" if behind else "")
            self.decision(DecisionType.ASSIGN, t["task_id"], wid, why, options, removed,
                          beliefs=[f"worker:{wid}", "zone:load"], level=AutonomyLevel.L0,
                          predicted_finish=self.eta(t["task_id"], now + comp.t_travel + comp.t_queue + comp.t_cong + comp.t_handle))
            return True
        return False

    def _award(self, t: dict, wid: str, rsv: str, bid_id: Optional[str], worker_zone: ZoneId, *, queued: bool = False,
               batch_id: Optional[str] = None, batch_ids: Optional[list[str]] = None) -> None:
        self.awarded[wid] = self.clock.now()
        fresh = self.ledger.task(t["task_id"])
        self.send(Event.AWARD, Award(task_id=t["task_id"], reservation_id=rsv, worker_id=wid, owner_zone=self.zone,
                                     worker_zone=worker_zone, bid_id=bid_id, lease_expires_sim=fresh["lease_expires_sim"],
                                     task=task_created_from_row(fresh), queued=queued, batch_id=batch_id,
                                     batch_task_ids=batch_ids), correlation_id=t["order_id"] or t["task_id"],
                  causation_id=self.cnet.bid_msgs.get(bid_id) if bid_id else None)    # an award answers its bid
        self.period_msgs += 1

    # ---------------------------------------------------------------- batching (A2)
    def _assign_batches(self, waiting: list[dict]) -> list[dict]:
        """Batch only when there is more waiting picking work than idle workers to take it."""
        now = self.clock.now()
        cfg = self.cfg
        idle = [w for w in self.local_workers() if w.status.value == "AVAILABLE" and not w.active_task_id
                and w.worker_id not in self.awarded and w.worker_id not in self.cnet.held_workers()]
        pick = [t for t in waiting if t["task_type"] == "PICKING" and t["priority"] != Priority.URGENT.value]
        if not idle or len(pick) < 2 or len(pick) <= len(idle):
            return waiting
        depot = f"{self.zone.value}-HUB"
        dist = self.world.distance
        speed = cfg["worker_speed_mps"]

        def finish_ok(b: list[dict]) -> bool:
            nodes = [x["graph_node"] for x in b]
            o = sequence(depot, nodes, dist, cfg["two_opt_max_passes"])
            tt, cur = now, depot
            for i in o:
                tt += dist(cur, nodes[i]) / speed + b[i]["est_duration_s"]
                cur = nodes[i]
                # same test as the advertise trigger: a stop the batch makes "predicted late" stays out of it
                if b[i]["deadline_sim"] is not None and tt > b[i]["deadline_sim"] - self.margin:
                    return False
            return True

        used: set[str] = set()
        free = len(idle)
        # never concentrate work: about one batch per idle worker
        for b in form_batches(pick, cfg, depot, dist, finish_ok, max_tasks=math.ceil(len(pick) / len(idle))):
            if free <= 0:
                break
            if len(b) < 2:
                continue
            if self._assign_batch(b):
                used |= {t["task_id"] for t in b}
                free -= 1
        return [t for t in waiting if t["task_id"] not in used]

    def _assign_batch(self, b: list[dict]) -> bool:
        now = self.clock.now()
        cfg = self.cfg
        excl = set().union(*(self.excluded(t["task_id"]) for t in b)) | set(self.awarded) | self.cnet.held_workers()
        cands, removed = eligible(self.workers.values(), b[0], now, cfg, zone=self.zone.value, exclude=excl,
                                  seen=self.seen, stale_s=cfg["heartbeat_s"] * cfg["offline_after_missed"])
        cong = self.congested()
        H = cfg["zone_load_horizon_s"]
        nodes = [t["graph_node"] for t in b]
        scored = []
        for w in cands:
            order = sequence(w.location, nodes, self.world.distance, cfg["two_opt_max_passes"])
            seq = [b[i] for i in order]
            legs, cur, ok = [], w.location, True
            for t in seq:
                tr, cg = self.world.route_cost_s(cur, t["graph_node"], speed_of(w, cfg), cong, cfg["congestion_edge_penalty"])
                if math.isinf(tr):
                    ok = False
                    break
                legs.append((tr, cg, self.est.predict(f"handle:{w.worker_id}:{t['task_type']}", t["est_duration_s"])))
                cur = t["graph_node"]
            if not ok:
                removed.append(RemovedOption(option=w.worker_id, constraint="NO_ROUTE"))
                continue
            load = min(1.0, sum(sum(l) for l in legs) / H)
            cost, terms, fins = batch_cost_seconds(legs, [t["deadline_sim"] for t in seq], cfg, now, load)
            scored.append((cost, load, w.worker_id, w, seq, terms, fins, legs))
        scored.sort(key=lambda x: x[:3])
        options = option_scores([(s[2], s[0], s[5]) for s in scored[:TOP_OPTIONS]])
        for cost, load, wid, w, seq, terms, fins, legs in scored:
            rows = [self.ledger.task(t["task_id"]) for t in seq]
            if any(r is None or r["state"] != "AVAILABLE" for r in rows):
                return False
            ids = [r["task_id"] for r in rows]
            route_s = sum(l[0] + l[1] for l in legs)
            try:
                batch_id, rsvs = self.ledger.reserve_batch(ids, wid, self.zone.value, [r["version"] for r in rows], now,
                                                           sequence=ids, route_time_s=round(route_s, 3))
            except Rejected:
                continue
            except Conflict:
                return False
            plain = route_length(w.location, [r["graph_node"] for r in rows], self.world.distance)
            for k, (r, rsv, fin) in enumerate(zip(rows, rsvs, fins)):
                self._award(r, wid, rsv, None, w.zone, batch_id=batch_id, batch_ids=ids)
                self.decision(DecisionType.ASSIGN, r["task_id"], wid,
                              f"batch {batch_id}: stop {k + 1} of {len(ids)}, route {plain:.0f} m / {route_s:.0f} s "
                              f"(nearest neighbour + 2-opt)", options, removed,
                              beliefs=[f"worker:{wid}", "zone:load"], level=AutonomyLevel.L0,
                              predicted_finish=self.eta(r["task_id"], fin))
            self.stats["batches"] += 1
            return True
        return False

    # ---------------------------------------------------------------- URGENT pre-emption (Z3)
    def _preempt_for(self, t: dict, cands: list, removed: list[RemovedOption]) -> bool:
        """No idle eligible worker for an URGENT task: take the best worker whose live task has NOT started
        (RESERVED / ACCEPTED) and is LOW / NORMAL. One pre-emption per worker per preempt_cooldown_s."""
        now = self.clock.now()
        cfg = self.cfg
        H = cfg["zone_load_horizon_s"]
        stale = cfg["heartbeat_s"] * cfg["offline_after_missed"]
        excl = self.excluded(t["task_id"]) | self.cnet.held_workers()
        victims = []
        for w in self.local_workers():
            wid = w.worker_id
            if wid in excl or now - self.preempted.get(wid, -math.inf) < cfg["preempt_cooldown_s"]:
                continue
            if not w.active_task_id or w.queued_task_id:
                continue
            if lookahead_ok(w, t, now, cfg, stale_s=stale, seen=self.seen) is not None:
                continue
            if any(self.ledger.stop_covers(s, zone=str(w.zone), node=w.location, worker=wid) for s in getattr(self, "_stops", ())):
                continue                                # a stopped worker cannot take the URGENT task either
            live = self.ledger.task(w.active_task_id)
            if not live or live["owner_zone"] != self.zone.value or live["assigned_worker"] != wid \
                    or live["state"] not in ("RESERVED", "ACCEPTED") or live["batch_id"] or live["queued_after"] \
                    or live["priority"] not in (Priority.LOW.value, Priority.NORMAL.value):
                continue
            c = components(w, t, self.world, self.est, cfg, self.congested(), load=min(1.0, self.effort_s(t) / H))
            if c is None:
                continue
            cost, terms = cost_seconds(c, cfg, now, t["deadline_sim"])
            victims.append((cost, c.load, wid, w, c, terms, live))
        if not victims:
            return False
        victims.sort(key=lambda v: v[:3])
        cost, _, wid, w, comp, terms, live = victims[0]
        try:
            self.ledger.preempt(live["task_id"], self.zone.value, now)
        except (Rejected, Conflict, LedgerError):
            return False
        self.preempted[wid] = now
        self.stats["preemptions"] += 1
        fresh = self.ledger.task(t["task_id"])
        options = option_scores([(f"{v[2]} (pre-empt {v[6]['task_id']})", v[0], v[5]) for v in victims[:TOP_OPTIONS]]
                                + [(c[2] + " (queued)", c[0], c[5]) for c in cands[:TOP_OPTIONS]])
        try:
            rsv = self.ledger.reserve_task(t["task_id"], wid, self.zone.value, fresh["version"], now)
        except (Rejected, Conflict):
            self.decision(DecisionType.PREEMPT, t["task_id"], None, f"released {live['task_id']} but could not reserve",
                          options, removed, level=AutonomyLevel.L1)
            return False
        self._award(fresh, wid, rsv, None, w.zone)
        self.decision(DecisionType.PREEMPT, t["task_id"], wid,
                      f"URGENT, no idle eligible worker: pre-empted {live['task_id']} ({live['priority']}, {live['state']})",
                      options, removed, beliefs=[f"worker:{wid}"], level=AutonomyLevel.L1,
                      predicted_finish=self.eta(t["task_id"], now + comp.t_travel + comp.t_cong + comp.t_handle))
        return True

    def _on_priority(self, env, p: PriorityUpdate) -> None:
        if p.priority == Priority.URGENT:
            self.urgent_orders.add(p.order_id)
        else:
            self.urgent_orders.discard(p.order_id)

    # ---------------------------------------------------------------- escalation and arbitration (Z2)
    def _escalate(self, t: dict) -> None:
        self.escalated[t["task_id"]] = self.clock.now()
        self.decision(DecisionType.ESCALATE, t["task_id"], "global-coordinator", "no bids after max hops",
                      level=AutonomyLevel.L2)
        self.send(Event.ESCALATED, Escalated(agent_id=self.name, level=AutonomyLevel.L2, subject=t["task_id"],
                                             reason="NO_BIDS_AT_MAX_HOPS", sim_time=self.clock.now()),
                  correlation_id=t["task_id"])

    def _on_arbitration(self, env, p: ArbitrationDecision) -> None:
        if p.subject not in self.escalated or not self._ledger_ok() or not self.cooperation:
            return
        t = self.ledger.task(p.subject)
        if not t or t["owner_zone"] != self.zone.value or t["state"] != "AVAILABLE":
            return
        ranking = list(p.ranking)
        if not ranking or ranking[0] == self.zone:
            self.decision(DecisionType.ESCALATE, t["task_id"], self.zone.value,
                          f"arbitration ranks my zone first ({','.join(z.value for z in ranking)}): keep the task",
                          level=AutonomyLevel.L2)
            return
        targets = [z for z in ranking if z != self.zone]
        finish = self.predicted_local_finish(t, 0)
        self.cnet.advertise(t, finish, f"ARBITRATION ranking {','.join(z.value for z in ranking)}", targets=targets,
                            radius=3)

    # ================================================================ pre-emptive loans (L6)
    def _loans(self, dt: float) -> None:
        cfg = self.cfg
        self._since_loan += dt
        if self._since_loan < cfg["loan_check_s"]:
            return
        self._since_loan = 0.0
        now = self.clock.now()
        me = self.zone.value
        active = {r["loan_id"] for r in self.ledger.active_loans(from_zone=me, preemptive=True)}
        self.loans_out = {k: v for k, v in self.loans_out.items() if k in active}
        for loan_id, L in sorted(self.loans_out.items()):
            f = self.forecast_of(L["to"])
            w = self.workers.get(L["worker"])
            if w is not None and (w.active_task_id or w.queued_task_id):
                continue                                         # finish the task first
            expired = now - L["since"] >= cfg["loan_max_s"]
            calm = f is not None and f["load_300s"] < cfg["loan_offer_below"]
            if not (expired or calm):
                continue
            try:
                self.ledger.end_loan(loan_id, now)
            except (Rejected, LedgerError):
                continue
            del self.loans_out[loan_id]
            self.decision(DecisionType.LOAN, loan_id, L["worker"],
                          f"loan to {L['to']} ended: " + ("loan_max_s reached" if expired else
                                                          f"forecast load_300 {f['load_300s']:.2f} < loan_offer_below"),
                          beliefs=[f"forecast:{L['to']}"], level=AutonomyLevel.L1)
        self.offers = {k: o for k, o in self.offers.items() if now - o["t"] <= 2 * cfg["loan_check_s"]}
        if not (cfg["preemptive_loans"] and self.cooperation) or self.load_300 >= cfg["loan_offer_below"]:
            return
        idle = [w for w in self.local_workers() if w.status.value == "AVAILABLE" and not w.active_task_id
                and not w.queued_task_id and w.home_zone == self.zone and w.worker_id not in self.awarded
                and w.worker_id not in self.cnet.held_workers()]
        if len(idle) < 2:
            return
        busy_to = {o["to"] for o in self.offers.values()} | {L["to"] for L in self.loans_out.values()}
        nbrs = sorted(((f["load_300s"], z.value) for z in zones_within(self.zone, 1)
                       if (f := self.forecast_of(z.value)) is not None), key=lambda x: (-x[0], x[1]))
        for load, z in nbrs:
            if load <= cfg["loan_request_above"]:
                break
            if z in busy_to:
                continue
            hub = f"{z}-HUB"
            w = min(idle, key=lambda w: (self.world.distance(w.location, hub), w.worker_id))
            self._offer_n += 1
            oid = f"OFFER-{me}-{self._offer_n:04d}"
            self.offers[oid] = {"to": z, "worker": w.worker_id, "t": now}
            self.send(Event.ASSISTANCE_OFFER, AssistanceOffer(request_id=oid, from_zone=self.zone, to_zone=ZoneId(z),
                                                              worker_ids=[w.worker_id], preemptive=True),
                      correlation_id=oid)
            self.period_msgs += 1
            self.decision(DecisionType.LOAN, oid, w.worker_id,
                          f"offer to {z}: forecast load_300 {me}={self.load_300:.2f} < {cfg['loan_offer_below']}, "
                          f"{z}={load:.2f} > {cfg['loan_request_above']}",
                          beliefs=["zone:load", f"forecast:{z}", f"worker:{w.worker_id}"], level=AutonomyLevel.L1)
            break

    def _on_assistance_offer(self, env, p: AssistanceOffer) -> None:
        """Borrower: accept a pre-emptive loan if one more worker cuts the predicted wait by more than the
        worker's travel time to this zone."""
        cfg = self.cfg
        if p.to_zone != self.zone or not p.preemptive or not p.request_id or not p.worker_ids:
            return
        if not (cfg["preemptive_loans"] and self.cooperation):
            return
        wid = p.worker_ids[0]
        w = self.workers.get(wid)
        start = w.location if w else f"{p.from_zone.value}-HUB"
        travel = self.world.distance(start, f"{self.zone.value}-HUB") / cfg["worker_speed_mps"]
        n = max(1, len(self.local_workers()))
        benefit = self.backlog_peak_s / n - self.backlog_peak_s / (n + 1)
        ok = benefit > travel
        self.decision(DecisionType.LOAN, p.request_id, wid if ok else None,
                      f"{'accept' if ok else 'decline'} loan from {p.from_zone.value}: wait cut {benefit:.0f}s "
                      f"vs travel {travel:.0f}s", beliefs=["zone:load"], level=AutonomyLevel.L1)
        if ok:
            self.send(Event.ASSISTANCE_REQUEST, AssistanceRequest(request_id=p.request_id, zone=p.from_zone, task_ids=[],
                                                                  workers_needed=1, reason="PREEMPTIVE_LOAN_ACCEPTED"),
                      correlation_id=p.request_id, causation_id=env.message_id)
            self.period_msgs += 1

    def _on_assistance_reply(self, env, p: AssistanceRequest) -> None:
        """Lender: the borrower accepted my offer -> start the loan in the ledger (WORKER_LOANED follows)."""
        o = self.offers.pop(p.request_id, None) if p.zone == self.zone else None
        if o is None or not self._ledger_ok():
            return
        now = self.clock.now()
        try:
            loan_id = self.ledger.start_loan(o["worker"], self.zone.value, o["to"], now, preemptive=True)
        except (Rejected, Conflict, LedgerError) as exc:
            self.decision(DecisionType.LOAN, p.request_id, None, f"loan not started: {exc}", level=AutonomyLevel.L1)
            return
        self.loans_out[loan_id] = {"to": o["to"], "worker": o["worker"], "since": now}
        self.decision(DecisionType.LOAN, loan_id, o["worker"], f"pre-emptive loan to {o['to']} started",
                      beliefs=[f"forecast:{o['to']}"], level=AutonomyLevel.L1)

    # ================================================================ custody (12)
    def _custody(self) -> None:
        now = self.clock.now()
        limit = self.cfg["custody_timeout_s"]

        def hb(z: ZoneId) -> float:
            return self.beliefs.get(f"hb:zone-agent-{z.value}", now)

        for n in zones_within(self.zone, 1):
            silent = now - hb(n) > limit
            if silent:
                # the alive neighbour with the lowest letter takes custody (deterministic, no double custody)
                alive = [z for z in zones_within(n, 1) if now - hb(z) <= limit or z == self.zone]
                if alive and min(alive, key=lambda z: z.value) == self.zone:
                    moved = self.ledger.take_custody(n.value, self.zone.value, now)
                    if moved:
                        self.custody.setdefault(n.value, set()).update(moved)
                        self.decision(DecisionType.CUSTODY, n.value, self.zone.value, f"took {len(moved)} waiting tasks",
                                      beliefs=[f"hb:zone-agent-{n.value}"], level=AutonomyLevel.L1)
            elif n.value in self.custody:
                back = self.ledger.return_custody(n.value, self.zone.value, self.custody.pop(n.value), now)
                self.stats["custody_returned"] += len(back)

    # ================================================================ planned routes (06 S5) and delays (S1)
    def planned_routes(self) -> list[tuple[str, str]]:
        """Active tasks (worker position -> task) plus the top 5 waiting tasks (hub -> task)."""
        hub = f"{self.zone.value}-HUB"
        out = []
        waiting = []
        for t in self._cache:
            if t["state"] in ACTIVE and t["assigned_worker"]:
                w = self.workers.get(t["assigned_worker"])
                out.append((w.location if w else hub, t["graph_node"]))
            elif t["state"] in WAITING:
                waiting.append(t)
        waiting.sort(key=lambda t: (-PRIORITY_WEIGHT[Priority(t["priority"])], t["deadline_sim"] or math.inf, t["task_id"]))
        out += [(hub, t["graph_node"]) for t in waiting[:5]]
        return out

    def aisle_delay_fraction(self) -> dict[str, float]:
        """Per own aisle: share of its tasks that wait longer than wait_target_s or pick longer than
        their estimate + T_ref_s (S1 'delay' evidence)."""
        now, cfg = self.clock.now(), self.cfg
        n: dict[str, int] = {}
        late: dict[str, int] = {}
        for t in self._cache:
            a = t["graph_node"]
            n[a] = n.get(a, 0) + 1
            if (t["state"] in WAITING and now - t["created_sim"] > cfg["wait_target_s"]) or \
                    (t["state"] == "IN_PROGRESS" and now - t["updated_sim"] > t["est_duration_s"] + cfg["T_ref_s"]):
                late[a] = late.get(a, 0) + 1
        return {a: late.get(a, 0) / n[a] for a in n}

    def signal_rows(self, sid: str, stype, key: str, severity, field: Optional[float], sources: int,
                    clears: Optional[str]) -> None:
        """Signals table (06): one row per activation; a clearing marks the activation inactive."""
        if not self._ledger_ok():
            return
        db, now = self.ledger.db, self.clock.now()
        if clears:
            db.execute("UPDATE signals SET active = 0, cleared_sim = ? WHERE signal_id = ?", (now, clears))
            return
        if db.rowcount("UPDATE signals SET field = ?, sources = ? WHERE signal_id = ?", (field, sources, sid)) == 0:
            db.execute("INSERT INTO signals (signal_id, signal_type, zone_id, signal_key, severity, field, sources, "
                       "activated_sim, ttl_s) VALUES (?,?,?,?,?,?,?,?,?)",
                       (sid, stype.value, self.zone.value, key, severity.value, field, sources, now, self.cfg["signal_ttl_s"]))

    # ================================================================ status (1 Hz and on change, Z4)
    def _publish_status(self, dt: float) -> None:
        self._since_status += dt
        self._since_forecast_row += dt
        changed = self._last_status_load is None or abs(self.load_now - self._last_status_load) > self.cfg["status_change_delta"]
        if self._since_status < self.cfg["zone_status_s"] and not changed and not self._status_due:
            return
        if changed and self._since_status < self.cfg["zone_status_s"]:
            self.stats["status_on_change"] += 1
        self._since_status = 0.0
        self._status_due = False
        self._last_status_load = self.load_now
        now = self.clock.now()
        local = self.local_workers()
        free = [w for w in local if w.status.value == "AVAILABLE" and not w.active_task_id and w.worker_id not in self.awarded]
        tasks = self._cache
        self.send(Event.ZONE_STATUS, ZoneStatus(
            zone=self.zone, mode=self.mode, load=round(self.load_now, 4),
            pending_tasks=sum(t["state"] in WAITING for t in tasks),
            active_tasks=sum(t["state"] in ACTIVE for t in tasks),
            workers_total=len(local), workers_available=len(free),
            loans_in=sum(w.home_zone != self.zone for w in local), loans_out=len(self.loans_out),
            active_signals=self.signals.active_signal_ids(),
            help_given=self.cnet.help_given, help_received=self.cnet.help_received,
            sim_time=now))
        self.send(Event.FORECAST_UPDATE, ForecastUpdate(
            zone=self.zone, load_now=round(self.load_now, 4), load_60s=round(self.load_60, 4),
            load_300s=round(self.load_300, 4), arrivals_per_min=round(self.arrivals.rate_per_s * 60, 4),
            idle_workers=len(free), sim_time=now))
        if self._since_forecast_row >= self.cfg["forecast_write_s"] and self._ledger_ok():
            self._since_forecast_row = 0.0
            db = self.ledger.db
            if db.rowcount("UPDATE forecasts SET load_now = ?, load_60 = ?, load_300 = ?, arrivals_per_min = ? "
                           "WHERE zone_id = ? AND sim_time = ?", (self.load_now, self.load_60, self.load_300,
                                                                  self.arrivals.rate_per_s * 60, self.zone.value, now)) == 0:
                db.execute("INSERT INTO forecasts VALUES (?,?,?,?,?,?)", (self.zone.value, now, self.load_now, self.load_60,
                                                                       self.load_300, self.arrivals.rate_per_s * 60))
