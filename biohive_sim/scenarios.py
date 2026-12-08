"""Scenario scripts (component 17, spec §14 and §16.3). Each returns the finished Simulation.

    from biohive_sim.scenarios import SCENARIOS
    sim = SCENARIOS["workload-spike"](seed=1, controller="BIOHIVE")

Spec scenarios 1-8 plus the exception flows of §11. All are deterministic for a given seed.
"""
from __future__ import annotations

import random
from typing import Callable

from biohive_contracts import Config, Controller

from .sim import Simulation

ORD_1024 = [("SKU-101", 2), ("SKU-205", 1), ("SKU-310", 3)]
C_SKUS = ["SKU-205", "SKU-310", "SKU-340", "SKU-230"]      # all stocked in zone C


def happy(seed: int = 0, controller: str = "BIOHIVE", **kw) -> Simulation:
    """Scenario 1: new multi-zone order ORD-1024 (zones A, C, D)."""
    sim = Simulation(seed=seed, controller=controller, **kw)
    sim.submit_order("ORD-1024", ORD_1024, "HIGH")   # most stock first -> zones A, C, D
    sim.run_until(sim.all_orders_done, timeout=300)
    return sim


def workload_spike(seed: int = 0, controller: str = "BIOHIVE", n: int = 15, **kw) -> Simulation:
    """Scenario 2: 15 orders land in zone C; C advertises, neighbours bid, workers are loaned."""
    sim = Simulation(seed=seed, controller=controller, **kw)
    for i in range(n):
        sim.submit_order(f"ORD-{3000 + i}", [(C_SKUS[i % 4], 1)], "NORMAL", prefer_zones=["C"], due_in_s=120)
    sim.run_until(sim.all_orders_done, timeout=900)
    return sim


def congestion(seed: int = 0, controller: str = "BIOHIVE", **kw) -> Simulation:
    """Scenario 3: aisle C-04 at 90 % -> pressure field passes 0.85 -> CONGESTION; cleared after it drops."""
    sim = Simulation(seed=seed, controller=controller, **kw)
    sim.command("FORCE_CONGESTION", aisle="C-04", occupancy=0.95)
    sim.run(90)
    for i in range(4):
        sim.submit_order(f"ORD-{3100 + i}", [("SKU-340", 1)], "NORMAL", prefer_zones=["C"])
    sim.run(30)
    sim.command("CLEAR_CONGESTION", aisle="C-04")
    sim.run_until(sim.all_orders_done, timeout=600)
    sim.run(60)
    return sim


def worker_failure(seed: int = 0, controller: str = "BIOHIVE", **kw) -> Simulation:
    """Scenario 4: the worker holding TASK-501 disappears mid-task; lease/offline returns the task."""
    sim = Simulation(seed=seed, controller=controller, **kw)
    sim.submit_order("ORD-1024", ORD_1024, "HIGH")   # most stock first -> zones A, C, D
    sim.run_until(lambda: (sim.ledger.task("TASK-501") or {}).get("state") in ("ACCEPTED", "IN_PROGRESS"), timeout=60)
    victim = sim.holder_of("TASK-501")
    sim.victim = victim
    sim.command("MAKE_UNAVAILABLE", worker_id=victim)
    sim.run_until(sim.all_orders_done, timeout=600)
    return sim


def lease_expiry(seed: int = 0, controller: str = "BIOHIVE", **kw) -> Simulation:
    """Workers that never answer an AWARD (deaf): each RESERVED lease expires, the silent worker is
    excluded for that task and the task is reassigned (or advertised when no local worker is left)."""
    sim = Simulation(seed=seed, controller=controller, deaf_workers=("W1", "R1", "R2"), **kw)
    sim.submit_order("ORD-1024", ORD_1024, "HIGH")   # most stock first -> zones A, C, D
    sim.run_until(sim.all_orders_done, timeout=600)
    return sim


def stock_conflict(seed: int = 0, controller: str = "BIOHIVE", **kw) -> Simulation:
    """Three orders want 30 x SKU-101 but only 80 exist: the third is rejected, nothing is oversold."""
    sim = Simulation(seed=seed, controller=controller, **kw)
    sim.results = [sim.submit_order(f"ORD-{2100 + i}", [("SKU-101", 30)], "NORMAL") for i in range(3)]
    sim.run_until(sim.all_orders_done, timeout=900)
    return sim


def coordinator_failure(seed: int = 0, controller: str = "BIOHIVE", **kw) -> Simulation:
    """Scenario 5: coordinator crashes. Owned work continues (AUTONOMOUS); new orders wait as RESERVED."""
    sim = Simulation(seed=seed, controller=controller, **kw)
    for i in range(6):
        sim.submit_order(f"ORD-{2200 + i}", [(C_SKUS[i % 4], 1), ("SKU-101", 1)], "NORMAL")
    sim.run(2)
    sim.command("DISCONNECT_COORDINATOR")
    sim.outage_start = sim.clock.now()
    sim.eligible_at_failure = [r["task_id"] for r in sim.db.all(
        "SELECT task_id FROM tasks WHERE state NOT IN ('COMPLETED','CANCELLED','FAILED')")]
    for i in range(3):
        sim.submit_order(f"ORD-{2300 + i}", [("SKU-120", 1)], "NORMAL")
    sim.run(90)
    sim.outage_end = sim.clock.now()
    sim.command("RECONNECT")
    sim.run_until(sim.all_orders_done, timeout=900)
    return sim


def zone_failure(seed: int = 0, controller: str = "BIOHIVE", **kw) -> Simulation:
    """Zone agent C crashes: after custody_timeout_s its neighbour takes C's WAITING tasks."""
    sim = Simulation(seed=seed, controller=controller, **kw)
    sim.command("DISCONNECT_ZONE", zone="C")
    for i in range(4):
        sim.submit_order(f"ORD-{2400 + i}", [(C_SKUS[i % 4], 1)], "NORMAL", prefer_zones=["C"])
    sim.run(120)
    sim.command("RECONNECT", zone="C")
    sim.run_until(sim.all_orders_done, timeout=900)
    return sim


def safety_stop(seed: int = 0, controller: str = "BIOHIVE", **kw) -> Simulation:
    """Safety (16): an operator stops zone C while ORD-1024 is being picked. C's task goes ON_HOLD with its
    lease paused and its worker halts; zones A and D finish. After the clear, C resumes and the order ships."""
    sim = Simulation(seed=seed, controller=controller, **kw)
    sim.submit_order("ORD-1024", ORD_1024, "HIGH")   # zones A, C, D
    sim.run_until(lambda: sim.db.scalar("SELECT COUNT(*) FROM tasks WHERE order_id = 'ORD-1024' "
                                        "AND state = 'IN_PROGRESS'") > 0, timeout=60)
    sim.safety_stop("ZONE", "C", "SPILL")
    sim.run(90)
    sim.safety_clear("ZONE", "C", "CLEANED")
    sim.run_until(sim.all_orders_done, timeout=300)
    return sim


def short_pick(seed: int = 0, controller: str = "BIOHIVE", **kw) -> Simulation:
    """Exception: the rack holds 2 fewer units than recorded -> adjust, re-bind, new task, cycle count."""
    sim = Simulation(seed=seed, controller=controller, **kw)
    sim.submit_order("ORD-1024", ORD_1024, "HIGH")   # most stock first -> zones A, C, D
    sim.step()                                        # coordinator plans and binds locations
    loc = sim.db.scalar("SELECT location_id FROM tasks WHERE order_id = 'ORD-1024' AND sku = 'SKU-310'")
    sim.command("SHORT_STOCK", sku="SKU-310", location=loc, missing=2)
    sim.run_until(sim.all_orders_done, timeout=600)
    sim.run(60)
    return sim


def cancellation(seed: int = 0, controller: str = "BIOHIVE", **kw) -> Simulation:
    """Exception: an order is cancelled after some lines are picked -> RETURN_TO_STOCK tasks."""
    sim = Simulation(seed=seed, controller=controller, **kw)
    sim.submit_order("ORD-1024", ORD_1024, "HIGH")   # most stock first -> zones A, C, D
    sim.run_until(lambda: sim.db.scalar("SELECT COUNT(*) FROM tasks WHERE order_id='ORD-1024' AND state='COMPLETED'") >= 1,
                  timeout=200)
    sim.returns = sim.cancel_order("ORD-1024")
    sim.run_until(lambda: not sim.db.one("SELECT 1 AS x FROM tasks WHERE task_type='RETURN_TO_STOCK' AND state NOT IN "
                                         "('COMPLETED','CANCELLED','FAILED')"), timeout=600)
    return sim


def database_down(seed: int = 0, controller: str = "BIOHIVE", **kw) -> Simulation:
    """Ledger unreachable mid-pick: zones DEGRADED, resources queue FACTS, replay on recovery (rule 12)."""
    sim = Simulation(seed=seed, controller=controller, **kw)
    sim.submit_order("ORD-1024", ORD_1024, "HIGH")   # most stock first -> zones A, C, D
    sim.run_until(lambda: sum(s in ("ACCEPTED", "IN_PROGRESS") for s in sim.task_states().values()) >= 2, timeout=60)
    sim.command("DATABASE_DOWN")
    sim.run(40)
    sim.command("DATABASE_UP")
    sim.run_until(sim.all_orders_done, timeout=600)
    return sim


def message_loss(seed: int = 0, controller: str = "BIOHIVE", loss: float = 0.2, n: int = 10, **kw) -> Simulation:
    """Scenario 8 (simplified): 20 % of all messages are lost. Leases and reconciliation recover."""
    sim = Simulation(seed=seed, controller=controller, bus_loss=loss, **kw)
    for i in range(n):
        sim.random_order()
        sim.run(5)
    sim.run_until(sim.all_orders_done, timeout=1500)
    return sim


def random_load(seed: int = 0, controller: str = "BIOHIVE", orders: int = 30, gap_s: float = 6.0, **kw) -> Simulation:
    """Evaluation load: Poisson-like arrivals with a priority mix."""
    sim = Simulation(seed=seed, controller=controller, **kw)
    for _ in range(orders):
        sim.random_order()
        sim.run(max(1, round(sim.rng.expovariate(1 / gap_s))))
    sim.run_until(sim.all_orders_done, timeout=1500)
    return sim


def _with_config(kw: dict, **forced) -> dict:
    """Copy of kw whose config has `forced` keys set on top of the caller's config (if any)."""
    base = kw.get("config") or Config()
    return {**kw, "config": Config(overrides={**base.as_dict(), **forced}, profile=base.profile)}


def random_load_multiline(seed: int = 0, controller: str = "BIOHIVE", orders: int = 30, gap_s: float = 5.0,
                          max_lines: int = 6, **kw) -> Simulation:
    """Batching evaluation (07 A2): random-load with orders of up to six lines."""
    sim = Simulation(seed=seed, controller=controller, **kw)
    for _ in range(orders):
        sim.random_order(max_lines=max_lines)
        sim.run(max(1, round(sim.rng.expovariate(1 / gap_s))))
    sim.run_until(sim.all_orders_done, timeout=1800)
    return sim


def noisy_congestion(seed: int = 0, controller: str = "BIOHIVE", duration_s: float = 600.0, **kw) -> Simulation:
    """S7: occupancy of C-04 and C-02 follows a mean-reverting random walk around 0.80 +/- 0.15.
    Field mode should publish far fewer CONGESTION / CLEARED pairs than threshold mode (S6)."""
    sim = Simulation(seed=seed, controller=controller, **kw)
    rng = random.Random(seed * 31 + 7)
    occ = {"C-04": 0.8, "C-02": 0.8}
    for k in range(int(duration_s)):
        for a in occ:
            occ[a] = min(0.95, max(0.65, occ[a] + 0.3 * (0.8 - occ[a]) + rng.gauss(0, 0.06)))
            sim.world.forced[a] = occ[a]
        if k % 40 == 0:
            sim.submit_order(f"ORD-{3600 + k}", [(C_SKUS[(k // 40) % 4], 1)], "NORMAL", prefer_zones=["C"])
        sim.step()
    for a in occ:
        sim.world.forced.pop(a, None)
    sim.run_until(sim.all_orders_done, timeout=600)
    sim.run(60)                                   # let the signals clear
    return sim


def predictable_wave(seed: int = 0, controller: str = "BIOHIVE", waves: int = 4, per_wave: int = 30,
                     period_s: float = 300.0, **kw) -> Simulation:
    """L6: every period_s zone C gets per_wave orders within 15 s (more than C's own workers clear in
    one period); the other zones get light load. With preemptive_loans on, an idle neighbour worker
    should reach C before the wave. sim.wave_starts lists the wave times."""
    sim = Simulation(seed=seed, controller=controller, **kw)
    rng = random.Random(seed * 17 + 3)
    light = ["SKU-101", "SKU-120"]
    n = 0
    sim.wave_starts = []
    for w in range(waves):
        start = sim.clock.now()
        sim.wave_starts.append(start)
        for i in range(per_wave):
            n += 1
            sim.submit_order(f"ORD-{4000 + n}", [(C_SKUS[n % 4], 1)], "NORMAL", prefer_zones=["C"], due_in_s=180)
            if i % 2 == 1:
                sim.step()
        while sim.clock.now() - start < period_s:
            if rng.random() < 1 / 45:
                n += 1
                sim.submit_order(f"ORD-{4000 + n}", [(rng.choice(light), 1)], "NORMAL", due_in_s=180)
            sim.step()
    sim.run_until(sim.all_orders_done, timeout=900)
    return sim


def urgent_preemption(seed: int = 0, controller: str = "BIOHIVE", **kw) -> Simulation:
    """Z3: every zone-C worker is on its way to NORMAL work when an URGENT order for C arrives."""
    sim = Simulation(seed=seed, controller=controller, **kw)
    workers = sim.db.scalar("SELECT COUNT(*) FROM workers WHERE home_zone = 'C'")
    for i in range(workers):
        sim.submit_order(f"ORD-{4500 + i}", [(C_SKUS[i % 4], 1)], "NORMAL", prefer_zones=["C"])
    sim.run(3)
    sim.submit_order("ORD-4599", [("SKU-340", 1)], "URGENT", prefer_zones=["C"], due_in_s=60)
    sim.urgent_order = "ORD-4599"
    sim.run_until(sim.all_orders_done, timeout=600)
    return sim


def congestion_loops(seed: int = 0, controller: str = "BIOHIVE", **kw) -> Simulation:
    """Scenario 3 on the loops layout (cross-aisles, two one-way aisles): congestion changes routes."""
    kw = _with_config(kw, layout="loops")
    sim = Simulation(seed=seed, controller=controller, **kw)
    sim.command("FORCE_CONGESTION", aisle="C-02", occupancy=0.95)
    sim.run(60)
    for i in range(12):
        sim.submit_order(f"ORD-{3700 + i}", [(["SKU-310", "SKU-340", "SKU-230"][i % 3], 1)], "NORMAL", prefer_zones=["C"])
        sim.run(5)
    sim.run_until(sim.all_orders_done, timeout=600)
    sim.command("CLEAR_CONGESTION", aisle="C-02")
    sim.run(30)
    return sim


SCENARIOS: dict[str, Callable[..., Simulation]] = {
    "happy": happy,
    "workload-spike": workload_spike,
    "congestion": congestion,
    "worker-failure": worker_failure,
    "lease-expiry": lease_expiry,
    "stock-conflict": stock_conflict,
    "coordinator-failure": coordinator_failure,
    "zone-failure": zone_failure,
    "short-pick": short_pick,
    "safety-stop": safety_stop,
    "cancellation": cancellation,
    "database-down": database_down,
    "message-loss": message_loss,
    "random-load": random_load,
    "random-load-multiline": random_load_multiline,
    "noisy-congestion": noisy_congestion,
    "predictable-wave": predictable_wave,
    "urgent-preemption": urgent_preemption,
    "congestion-loops": congestion_loops,
}
