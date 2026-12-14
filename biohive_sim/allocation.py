"""Allocation helpers shared by Zone Agents (07) and the central baselines (22).

eligible()          hard constraints FIRST (rule 5): availability, freshness, capability, battery, zone,
                    hold. Returns candidates plus the removed ones with the constraint that removed them.
lookahead_ok()      the same hard constraints for a BUSY worker (status ignored): may it queue a task? (A1)
components()        raw CostComponents for one worker and one task (route-aware travel, congestion
                    delay, learned handling time, load, battery penalty). from_node / t_queue / load
                    describe a look-ahead candidate that starts from where its current task ends.
form_batches()      group compatible waiting tasks into pick batches (07 F, A2)
sequence()          nearest neighbour, then 2-opt, on the layout graph (route length never grows)
"""
from __future__ import annotations

import math
from typing import Callable, Iterable, Optional, Sequence

from biohive_contracts import Config, Priority, ResourceType, WorkerStatus
from biohive_contracts.models import CostComponents, RemovedOption, WorkerStatusMsg

from .learning import EstimatorStore
from .world import World

BUSY_STATUSES = {WorkerStatus.ASSIGNED, WorkerStatus.IN_PROGRESS}


def _caps_ok(w: WorkerStatusMsg, need: set[str]) -> bool:
    have = {c.value for c in w.capabilities}
    return need <= have or (need == {"PICKING"} and "ROBOT_PICKING" in have)


def required_caps(task: dict) -> set[str]:
    return {c for c in (task["required_caps"] or "").split(",") if c}


def eligible(workers: Iterable[WorkerStatusMsg], task: dict, now: float, cfg: Config, *,
             zone: Optional[str] = None, exclude: Iterable[str] = (), stale_s: float = 15.0,
             seen: Optional[dict] = None) -> tuple[list[WorkerStatusMsg], list[RemovedOption]]:
    need = required_caps(task)
    out, removed, ex = [], [], set(exclude)
    for w in workers:
        why = None
        if zone is not None and w.zone.value != zone:
            continue                                           # not mine: not even an option
        if w.worker_id in ex:
            why = "EXCLUDED"
        elif seen is not None and now - seen.get(w.worker_id, -math.inf) > stale_s:
            why = "STALE_STATUS"
        elif w.status != WorkerStatus.AVAILABLE or w.active_task_id:
            why = f"STATUS_{w.status.value}"
        elif not _caps_ok(w, need):
            why = "CAPABILITY"
        elif w.resource_type == ResourceType.AMR and (w.battery or 0) < cfg["battery_min_for_task"]:
            why = "BATTERY_INSUFFICIENT"
        if why:
            removed.append(RemovedOption(option=w.worker_id, constraint=why))
        else:
            out.append(w)
    return out, removed


def lookahead_ok(w: WorkerStatusMsg, task: dict, now: float, cfg: Config, *, stale_s: float,
                 seen: Optional[dict] = None) -> Optional[str]:
    """Hard constraints for queueing a task behind a busy worker. None = allowed, else the reason."""
    if seen is not None and now - seen.get(w.worker_id, -math.inf) > stale_s:
        return "STALE_STATUS"
    if w.status not in BUSY_STATUSES:
        return f"STATUS_{w.status.value}"
    if w.queued_task_id:
        return "QUEUE_FULL"
    if not _caps_ok(w, required_caps(task)):
        return "CAPABILITY"
    if w.resource_type == ResourceType.AMR and (w.battery or 0) < cfg["battery_min_for_task"]:
        return "BATTERY_INSUFFICIENT"
    return None


def speed_of(w: WorkerStatusMsg, cfg: Config) -> float:
    return cfg["amr_speed_mps"] if w.resource_type == ResourceType.AMR else cfg["worker_speed_mps"]


def components(w: WorkerStatusMsg, task: dict, world: World, est: EstimatorStore, cfg: Config,
               congested: Iterable[str] = (), speed: Optional[float] = None, *, from_node: Optional[str] = None,
               t_queue: Optional[float] = None, load: Optional[float] = None) -> Optional[CostComponents]:
    sp = speed or speed_of(w, cfg)
    start = from_node or w.location
    t_travel, t_cong = world.route_cost_s(start, task["graph_node"], sp, congested, cfg["congestion_edge_penalty"])
    if math.isinf(t_travel):
        return None
    t_handle = est.predict(f"handle:{w.worker_id}:{task['task_type']}", task["est_duration_s"])
    q = w.queue_s if t_queue is None else t_queue
    node, tr = task["graph_node"], world.traffic
    if tr.capacity(node) is not None:                  # wait for an aisle slot, from the reservation table (07 B, 08)
        path = world.route(start, node)[0]
        edge_s = world.edge_len(path[-2], node) / sp if len(path) > 1 else 0.0
        t_cong += tr.expected_wait(node, tr.now + max(0.0, q) + t_travel - edge_s, 2 * edge_s + t_handle, w.worker_id)
    batt_pen = 0.0
    if w.resource_type == ResourceType.AMR and w.battery is not None:
        after = w.battery - (t_travel * sp) * cfg["battery_drain_per_m"]
        if after < cfg["battery_opportunity_charge"]:
            batt_pen = (cfg["battery_opportunity_charge"] - after) / cfg["battery_charge_per_s"]
    ld = w.load if load is None else load
    return CostComponents(t_travel=round(t_travel, 3), t_queue=round(max(0.0, q), 3), t_cong=round(t_cong, 3),
                          t_handle=round(t_handle, 3), load=min(1.0, max(0.0, ld)), cap_match=1.0,
                          battery_penalty=round(batt_pen, 3))


# ---------------------------------------------------------------- batching and pick sequence (07 F)
Dist = Callable[[str, str], float]


def route_length(start: Optional[str], nodes: Sequence[str], dist: Dist, end: Optional[str] = None) -> float:
    path = ([start] if start is not None else []) + list(nodes) + ([end] if end is not None else [])
    return sum(dist(a, b) for a, b in zip(path, path[1:]))


def sequence(start: str, nodes: Sequence[str], dist: Dist, max_passes: int = 50) -> list[int]:
    """Open pick route from `start` through every node: nearest neighbour, then 2-opt.
    Returns the visiting order as indices into `nodes`. 2-opt never makes the route longer."""
    n = len(nodes)
    if n <= 1:
        return list(range(n))
    left, order, cur = set(range(n)), [], start
    while left:
        nxt = min(left, key=lambda i: (dist(cur, nodes[i]), i))
        order.append(nxt)
        left.discard(nxt)
        cur = nodes[nxt]

    def length(o: list[int]) -> float:
        return route_length(start, [nodes[i] for i in o], dist)

    best = length(order)
    for _ in range(max_passes):
        improved = False
        for i in range(0, n - 1):
            for j in range(i + 1, n):
                cand = order[:i] + order[i:j + 1][::-1] + order[j + 1:]
                L = length(cand)
                if L < best - 1e-6:
                    order, best, improved = cand, L, True
        if not improved:
            break
    return order


def form_batches(waiting: Sequence[dict], cfg: Config, depot: str, dist: Dist,
                 finish_ok: Optional[Callable[[list[dict]], bool]] = None,
                 max_tasks: Optional[int] = None) -> list[list[dict]]:
    """Group compatible waiting tasks (spec 07 F). A task joins a batch only if
       units stay within tote_capacity_units, its deadline is within batch_max_deadline_spread_s of the
       batch's earliest, it needs the same capabilities, it is not URGENT, the batch has room
       (batch_max_tasks), adding it costs LESS travel than doing it alone (route gain > 0), and
       finish_ok(batch) still holds (no task predicted late because of the batch).
       max_tasks (default batch_max_tasks) caps the batch size, e.g. to spread work over the idle workers."""
    cap = min(cfg["batch_max_tasks"], max_tasks or cfg["batch_max_tasks"])
    order = sorted(waiting, key=lambda t: (-_prio(t), t["deadline_sim"] if t["deadline_sim"] is not None else math.inf,
                                           t["task_id"]))
    batches: list[list[dict]] = []
    for t in order:
        if _prio(t) >= 4:                                 # URGENT goes alone
            batches.append([t])
            continue
        placed = False
        for b in batches:
            if _prio(b[0]) >= 4 or len(b) >= cap:
                continue
            if sum(x["remaining_qty"] or x["quantity"] for x in b) + (t["remaining_qty"] or t["quantity"]) \
                    > cfg["tote_capacity_units"]:
                continue
            dls = [x["deadline_sim"] for x in b if x["deadline_sim"] is not None]
            if t["deadline_sim"] is not None and dls and abs(t["deadline_sim"] - min(dls)) > cfg["batch_max_deadline_spread_s"]:
                continue
            if required_caps(t) != required_caps(b[0]) or t["task_type"] != b[0]["task_type"]:
                continue
            if route_gain(b, t, depot, dist, cfg["two_opt_max_passes"]) <= 1e-6:
                continue
            if finish_ok is not None and not finish_ok(b + [t]):
                continue
            b.append(t)
            placed = True
            break
        if not placed:
            batches.append([t])
    return batches


def route_gain(batch: Sequence[dict], t: dict, depot: str, dist: Dist, max_passes: int = 50) -> float:
    """Travel saved by adding t to the batch instead of a separate round trip from the depot."""
    nodes = [x["graph_node"] for x in batch]
    before = route_length(depot, nodes, dist, depot)
    after_nodes = nodes + [t["graph_node"]]
    o = sequence(depot, after_nodes, dist, max_passes=max_passes)
    after = route_length(depot, [after_nodes[i] for i in o], dist, depot)
    alone = dist(depot, t["graph_node"]) + dist(t["graph_node"], depot)
    return alone - (after - before)


def _prio(t: dict) -> int:
    return {"LOW": 1, "NORMAL": 2, "HIGH": 3, "URGENT": 4}[Priority(t["priority"]).value]
