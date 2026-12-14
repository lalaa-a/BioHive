"""Section 06, Testing Your Solution: the core mechanism in two reproducible scenarios.

The core mechanism is BIO-HIVE's decentralised allocation: zone agents score workers with the shared cost in
seconds, cooperate through the contract net and loans, and resource agents move under space-time reservations.
Each scenario runs BIO-HIVE and a simple heuristic baseline on exactly the same data:

  01 normal   the evaluation profile: 30 random orders, one every 6 s on average (exponential gaps),
              1 to 3 lines of 1 to 3 units, priorities 60 % NORMAL, 30 % HIGH, 10 % URGENT
  02 stress   the same window with 30 % more orders (39), aisle B-02 blocked from 30 s to 150 s, and stock
              records that overstate both racks of SKU-310 by 3 units (found only when a picker gets there)

  baseline    B1_GREEDY: one central controller gives each waiting task to the nearest free eligible worker,
              in priority order. Same workers, routing, ledger and telemetry as BIO-HIVE (spec 22).
              B2_OPTIMIZER (central Hungarian assignment with BIO-HIVE's own cost) is reported for context.

Orders are generated from their own random stream (seed), not the simulator's, so every controller gets the
same orders at the same simulated times. Evaluation seeds are 1000+ (tuning uses 100+, spec 16.6).

    python section06.py                       # 10 seeds, writes results/section06.md
    python section06.py --seeds 30 --out results/section06_30.md
"""
from __future__ import annotations

import argparse
import math
import random
import statistics as st
from dataclasses import dataclass, field
from pathlib import Path

from scipy import stats

from biohive_sim.sim import Simulation

SKUS = ["SKU-101", "SKU-120", "SKU-205", "SKU-230", "SKU-310", "SKU-340", "SKU-450", "SKU-560"]
PRIORITY_MIX = (("NORMAL", 0.6), ("HIGH", 0.3), ("URGENT", 0.1))
NORMAL_ORDERS, NORMAL_GAP_S = 30, 6.0
STRESS_FACTOR = 1.3                                        # 30 % more orders in the same window
BLOCKED_AISLE, BLOCK_FROM_S, BLOCK_TO_S = "B-02", 30.0, 150.0
SHORT_SKU, SHORT_LOCATIONS, SHORT_UNITS = "SKU-310", ("D-01-R02", "C-03-R02"), 3     # every rack that holds it
TIMEOUT_S = 1800.0
SEED0 = 1000
CONTROLLERS = ("BIOHIVE", "B1_GREEDY", "B2_OPTIMIZER")
BASELINE = "B1_GREEDY"

METRICS = [  # key, label, unit, better
    ("orders_ready", "Orders completed", "", "higher"),
    ("order_time_mean_s", "Order cycle time, mean", "s", "lower"),
    ("order_time_p95_s", "Order cycle time, p95", "s", "lower"),
    ("on_time_rate", "On-time rate", "", "higher"),
    ("travel_m_per_unit", "Travel per unit picked", "m", "lower"),
    ("messages_per_task", "Messages per task", "", "lower"),
    ("invariant_violations", "Invariant violations", "", "lower"),
]


@dataclass(frozen=True)
class Order:
    at_s: float
    order_id: str
    lines: tuple[tuple[str, int], ...]
    priority: str


@dataclass
class Run:
    scenario: str
    controller: str
    seed: int
    kpis: dict
    orders: list[Order]
    rejected: int = 0
    finished: bool = True
    contract_errors: int = 0
    short_picks_found: int = 0
    through_blocked: list[str] = field(default_factory=list)    # movers that passed THROUGH the blocked aisle
    picked_in_blocked: list[str] = field(default_factory=list)  # movers that went in for their own task there
    sim: Simulation | None = None


def make_orders(seed: int, n: int, mean_gap_s: float) -> list[Order]:
    """The scenario's input, from its own random stream: identical for every controller."""
    rng = random.Random(seed)
    out, t = [], 0.0
    for i in range(n):
        lines = tuple((s, rng.randint(1, 3)) for s in rng.sample(SKUS, rng.randint(1, 3)))
        r, acc, prio = rng.random(), 0.0, "NORMAL"
        for p, w in PRIORITY_MIX:
            acc += w
            if r <= acc:
                prio = p
                break
        out.append(Order(float(round(t)), f"ORD-{5000 + i}", lines, prio))
        t += rng.expovariate(1 / mean_gap_s)
    return out


def scenario_input(scenario: str, seed: int) -> list[Order]:
    if scenario == "normal":
        return make_orders(seed, NORMAL_ORDERS, NORMAL_GAP_S)
    if scenario == "stress":
        return make_orders(seed, math.ceil(NORMAL_ORDERS * STRESS_FACTOR), NORMAL_GAP_S / STRESS_FACTOR)
    raise ValueError(scenario)


def run(scenario: str, controller: str, seed: int, keep_sim: bool = False) -> Run:
    """Drive one simulation: orders at their arrival times; in `stress` also the blocked aisle and bad records."""
    orders = scenario_input(scenario, seed)
    sim = Simulation(seed=seed, controller=controller)
    stress = scenario == "stress"
    if stress:
        for loc in SHORT_LOCATIONS:
            sim.command("SHORT_STOCK", sku=SHORT_SKU, location=loc, missing=SHORT_UNITS)
    events: list[tuple[float, int, object]] = [(o.at_s, 1, o) for o in orders]
    if stress:
        events += [(BLOCK_FROM_S, 0, "BLOCK_AISLE"), (BLOCK_TO_S, 0, "UNBLOCK_AISLE")]
    events.sort(key=lambda e: (e[0], e[1]))

    # BLOCK_AISLE closes the aisle to through traffic; a mover whose own task is in it may still go in (as on dev,
    # resource_agent._walk). The full closure is the aisle safety stop (16).
    rejected, through, picking = 0, [], []
    where = {w: r.node for w, r in sim.resources.items()}

    def tick() -> None:
        sim.step()
        for w, r in sim.resources.items():          # a mover that steps INTO the aisle while it is blocked
            if BLOCKED_AISLE in sim.world.blocked and r.node == BLOCKED_AISLE and where[w] != BLOCKED_AISLE:
                own = r.task is not None and r.task.graph_node == BLOCKED_AISLE
                (picking if own else through).append(f"{w}@{sim.clock.now():g}s")
            where[w] = r.node

    for at, _, what in events:
        while sim.clock.now() < at:
            tick()
        if isinstance(what, Order):
            ok, _ = sim.submit_order(what.order_id, list(what.lines), what.priority)
            rejected += not ok
        else:
            sim.command(what, aisle=BLOCKED_AISLE)
    end = sim.clock.now() + TIMEOUT_S
    while not sim.all_orders_done() and sim.clock.now() < end:
        tick()
    shorts = sim.db.scalar("SELECT COUNT(*) FROM inventory_transactions WHERE txn_type = 'ADJUST'") or 0
    return Run(scenario, controller, seed, sim.kpis(), orders, rejected, sim.all_orders_done(), len(sim.bus.errors),
               shorts, through, picking, sim if keep_sim else None)


# ---------------------------------------------------------------- report
def mean_ci(xs: list[float]) -> tuple[float, float]:
    """Mean and the half-width of its 95 % confidence interval (t distribution)."""
    xs = [x for x in xs if x == x]
    if not xs:
        return float("nan"), float("nan")
    if len(xs) < 2:
        return st.mean(xs), 0.0
    return st.mean(xs), stats.t.ppf(0.975, len(xs) - 1) * st.stdev(xs) / math.sqrt(len(xs))


def _fmt(m: float, h: float, unit: str) -> str:
    if m != m:
        return "n/a"
    d = 3 if abs(m) < 2 else 1
    return f"{m:.{d}f} ± {h:.{d}f}" + (f" {unit}" if unit else "")


INPUT = {
    "normal": lambda n: (f"{n} random orders per seed, exponential gaps averaging {NORMAL_GAP_S:g} s, 1 to 3 lines of "
                         "1 to 3 units over 8 SKUs, priorities 60 % NORMAL / 30 % HIGH / 10 % URGENT. Four zones, 12 "
                         "people and 4 robots, default configuration, no faults."),
    "stress": lambda n: (f"{n} orders per seed in the same window (+30 %, gaps averaging "
                         f"{NORMAL_GAP_S / STRESS_FACTOR:.1f} s). Aisle {BLOCKED_AISLE} (most of SKU-120) blocked from "
                         f"{BLOCK_FROM_S:g} s to {BLOCK_TO_S:g} s: closed to through traffic, routes re-planned "
                         "around it (a picker with a task inside may still go in). "
                         f"The stock records of both racks of {SHORT_SKU} "
                         f"({', '.join(SHORT_LOCATIONS)}) overstate them by {SHORT_UNITS} units each; nothing tells "
                         "the system until a picker finds a rack short."),
}
BASELINE_TEXT = ("B1 greedy: a central controller gives each waiting task to the nearest free eligible worker, in "
                 "priority order. Same orders at the same times, same workers, routing, ledger and faults. B2 (central "
                 "Hungarian assignment with BIO-HIVE's own cost) is shown for context.")
METRIC_TEXT = ("Order cycle time = order arrival to READY_FOR_DISPATCH (picks done, packed), from the order status "
               "history in the database. On-time = ready by the order's due time. Travel per unit = metres walked or "
               "driven per unit picked. Messages per task excludes telemetry. Invariant violations are counted every "
               "tick by the invariant monitor. Mean ± 95 % CI over seeds; p = two-sided Mann-Whitney U, BIO-HIVE "
               "against B1, on the per-seed values.")


def report(seeds: list[int], runner=None) -> str:
    runner = runner or run
    runs = {(s, c, k): runner(s, c, k) for s in ("normal", "stress") for c in CONTROLLERS for k in seeds}
    out = ["# Section 06: Testing the solution", "",
           f"Generated by `python section06.py --seeds {len(seeds)}` (seeds {seeds[0]} to {seeds[-1]}). "
           "Every number below is reproducible from that command; the checks are in `tests/test_section06.py`.", ""]
    for scenario, title in (("normal", "01 Normal conditions"), ("stress", "02 Stress and exceptions")):
        out += [f"## {title}", "", "| Field | Record |", "| --- | --- |",
                f"| Input | {INPUT[scenario](len(scenario_input(scenario, seeds[0])))} |",
                f"| Baseline | {BASELINE_TEXT} |",
                "| Result | The table below. |",
                f"| Metric | {METRIC_TEXT} |", "",
                "| Metric | BIO-HIVE | B1 greedy (baseline) | B2 optimizer | BIO-HIVE vs B1 | p |",
                "| --- | --- | --- | --- | --- | --- |"]
        for key, label, unit, better in METRICS:
            vals = {c: [runs[(scenario, c, k)].kpis[key] for k in seeds] for c in CONTROLLERS}
            mb, m1 = mean_ci(vals["BIOHIVE"])[0], mean_ci(vals[BASELINE])[0]
            delta = f"{(mb - m1) / m1 * 100:+.1f} %" if m1 and m1 == m1 and mb == mb else "n/a"
            try:
                p = stats.mannwhitneyu(vals["BIOHIVE"], vals[BASELINE], alternative="two-sided").pvalue
                ptxt = ("<0.001" if p < 0.001 else f"{p:.3f}") if p == p else "n/a"
            except ValueError:
                ptxt = "n/a"
            cells = " | ".join(_fmt(*mean_ci(vals[c]), unit) for c in CONTROLLERS)
            out.append(f"| {label} ({better} is better) | {cells} | {delta} | {ptxt} |")
        checks = []
        for c in CONTROLLERS:
            rs = [runs[(scenario, c, k)] for k in seeds]
            txt = (f"{c}: {sum(r.rejected for r in rs)} orders rejected at intake, {sum(not r.finished for r in rs)} "
                   f"runs timed out, {sum(r.contract_errors for r in rs)} contract errors")
            if scenario == "stress":
                txt += (f", {sum(r.short_picks_found for r in rs)} short picks found and the stock record corrected, "
                        f"{sum(len(r.through_blocked) for r in rs)} movers passed through the blocked aisle "
                        f"({sum(len(r.picked_in_blocked) for r in rs)} went in for their own pick)")
            checks.append(txt)
        out += ["", "Checks over all seeds: " + "; ".join(checks) + ".", ""]
    out += ["## Limits", "",
            "- A simulated toy warehouse: 4 zones, 16 resources, handling times of 20 s ± 20 %. The numbers compare "
            "mechanisms with each other on the same data, not with a real site.",
            "- One order profile and one stress mix. Other mixes (larger orders, other blocked aisles, sensor noise) "
            "can rank the controllers differently; see `run_eval.py` and `docs/decisions.md`.",
            "- The baselines are simple on purpose. B1 sends a worker across zones as soon as one is free; a "
            "smarter heuristic would narrow the gap.",
            "- On-time rate is close to 1 for every controller in this profile, so it separates them poorly; the "
            "differences in it are within noise.",
            "- Cycle time includes the packing stub (10 s at 2 stations), the same for every controller.",
            f"- {len(seeds)} seeds per cell: intervals and p-values describe the spread over seeds only.", ""]
    return "\n".join(out)


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--seeds", type=int, default=10)
    ap.add_argument("--out", default="results/section06.md")
    a = ap.parse_args()
    text = report(list(range(SEED0, SEED0 + a.seeds)))
    Path(a.out).write_text(text, encoding="utf-8")
    print(text)


if __name__ == "__main__":
    main()
