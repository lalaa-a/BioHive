"""Evaluation runner (spec §16): scenarios x controllers x seeds, with 95 % confidence intervals.

    python run_eval.py                                  # workload-spike + random-load, 4 controllers, 10 seeds
    python run_eval.py --seeds 30 --scenarios workload-spike random-load coordinator-failure
    python run_eval.py --ablations                      # BIO-HIVE with one mechanism off at a time (M1 guide 11)
    python run_eval.py --profile tuned-v1               # every run uses config/profiles/tuned-v1.json
    python run_eval.py --ablations --jobs 8 --out results/ablations.txt --csv results/ablations.csv

Mann-Whitney U compares each controller / variant with full BIO-HIVE on order completion time.
Use separate seeds for tuning and for evaluation (spec §16.6); this script uses seeds 1000+
(tune.py uses 100+).
"""
from __future__ import annotations

import argparse
import csv
import json
import math
import statistics as st
import subprocess
import sys
import uuid
from multiprocessing import Pool
from pathlib import Path

from scipy import stats

from biohive_contracts import Config, Controller
from biohive_sim.scenarios import SCENARIOS

METRICS = ["order_time_mean_s", "order_time_p95_s", "on_time_rate", "allocation_latency_mean_s", "messages_per_task",
           "autonomy_share", "zone_load_cv", "utilization_mean", "invariant_violations"]
M1_METRICS = ["travel_m_per_unit", "ads_per_task", "congestion_activations", "forecast_mae_60", "eta_mae_s",
              "wait_C_mean_s", "urgent_order_time_s", "slot_wait_s"]

# M1 guide section 11: one mechanism off at a time. (variant, controller, overrides)
ABLATIONS: dict[str, tuple[str, dict]] = {
    "full": ("BIOHIVE", {}),
    "no_cooperation": ("B3_NO_COOP", {}),
    "threshold_signals": ("BIOHIVE", {"signals_mode": "threshold"}),
    "no_congestion_routing": ("BIOHIVE", {"congestion_edge_penalty": 0.0}),
    "no_load_spreading": ("BIOHIVE", {"lambda_load": 0.0}),
    "no_prediction": ("BIOHIVE", {"advertise_margin_s": 0.0, "advertise_gain_check": False, "bandit_enabled": False}),
    "no_lookahead": ("BIOHIVE", {"lookahead_s": 0.0}),
    "no_batching": ("BIOHIVE", {"batching": False}),
    "no_preemptive_loans": ("BIOHIVE", {"preemptive_loans": False}),
    "no_preemption": ("BIOHIVE", {"preemption": False}),
    "no_online_learning": ("BIOHIVE", {"bandit_enabled": False}),
    "no_movement_reservations": ("BIOHIVE", {"movement_reservations": False}),
}


def load_profile(name: str | None) -> dict:
    if not name or name == "default":
        return {}
    path = Path(__file__).parent / "config" / "profiles" / f"{name}.json"
    return dict(json.loads(path.read_text())["overrides"])


def ci95(xs: list[float]) -> tuple[float, float]:
    xs = [x for x in xs if not math.isnan(x)]
    if len(xs) < 2:
        return (xs[0] if xs else float("nan"), 0.0)
    m, s = st.mean(xs), st.stdev(xs)
    return m, stats.t.ppf(0.975, len(xs) - 1) * s / math.sqrt(len(xs))


def git_commit() -> str:
    try:
        return subprocess.check_output(["git", "rev-parse", "--short", "HEAD"], stderr=subprocess.DEVNULL).decode().strip()
    except Exception:
        return "unknown"


def one_run(job: tuple) -> dict:
    sc, ctl, variant, ov, profile, seed = job
    sim = SCENARIOS[sc](seed=seed, controller=ctl, config=Config(overrides=ov, profile=profile))
    return {"run_id": uuid.uuid4().hex[:8], "scenario": sc, "controller": ctl, "variant": variant, "profile": profile,
            "seed": seed, "mode": "A", **sim.kpis()}


def num(x) -> float:
    return float("nan") if x is None else float(x)


def table(runs: list[dict], scenarios: list[str], variants: list[tuple], seeds: int, metrics: list[str]) -> list[str]:
    out = []
    for sc in scenarios:
        out.append(f"== {sc} ({seeds} seeds, mean +/- 95% CI)")
        out.append(f"{'controller/variant':<30}" + "".join(f"{m[:20]:>24}" for m in metrics))
        ref = [r["order_time_mean_s"] for r in runs if r["scenario"] == sc and r["controller"] == "BIOHIVE"
               and r["variant"] == "full"]
        for ctl, variant, _ in variants:
            rows = [r for r in runs if r["scenario"] == sc and r["controller"] == ctl and r["variant"] == variant]
            cells = []
            for m in metrics:
                mean, h = ci95([num(r[m]) for r in rows])
                cells.append(f"{mean:>13.3f} +/-{h:<7.3f}")
            label = ctl if variant == "full" else (variant if ctl == "BIOHIVE" else f"{ctl}/{variant}")
            line = f"{label:<30}" + "".join(f"{c:>24}" for c in cells)
            xs = [r["order_time_mean_s"] for r in rows]
            if ref and (ctl != "BIOHIVE" or variant != "full") and len(xs) > 1:
                try:
                    line += f"   MWU p={stats.mannwhitneyu(ref, xs).pvalue:.3f}"
                except ValueError:
                    pass
            out.append(line)
        out.append("")
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--scenarios", nargs="+", default=["workload-spike", "random-load"])
    ap.add_argument("--controllers", nargs="+", default=[c.value for c in Controller])
    ap.add_argument("--seeds", type=int, default=10)
    ap.add_argument("--first-seed", type=int, default=1000)
    ap.add_argument("--ablations", action="store_true")
    ap.add_argument("--only", nargs="+", default=None, help="ablation variants to run (with --ablations)")
    ap.add_argument("--profile", default="default", help="config/profiles/<name>.json overrides for every run")
    ap.add_argument("--member1", action="store_true", help="also print the Member 1 mechanism metrics")
    ap.add_argument("--jobs", type=int, default=1)
    ap.add_argument("--csv", default=None)
    ap.add_argument("--out", default=None, help="also write the tables to this text file")
    a = ap.parse_args()

    base = load_profile(a.profile)
    variants = [(c, "full", {}) for c in a.controllers]
    if a.ablations:
        names = a.only or list(ABLATIONS)
        variants = [(ABLATIONS[n][0], n, ABLATIONS[n][1]) for n in names]
    jobs = [(sc, ctl, variant, {**base, **ov}, a.profile, s) for sc in a.scenarios for ctl, variant, ov in variants
            for s in range(a.first_seed, a.first_seed + a.seeds)]
    if a.jobs > 1:
        with Pool(a.jobs) as pool:
            runs = pool.map(one_run, jobs, chunksize=1)
    else:
        runs = [one_run(j) for j in jobs]
    commit = git_commit()
    for r in runs:
        r["commit"] = commit

    metrics = METRICS + (M1_METRICS if a.member1 or a.ablations else [])
    head = [f"# run_eval.py {' '.join(sys.argv[1:])}", f"# profile {a.profile}, seeds {a.first_seed}..{a.first_seed + a.seeds - 1}", ""]
    lines = head + table(runs, a.scenarios, variants, a.seeds, metrics)
    print("\n".join(lines))
    if a.out:
        Path(a.out).write_text("\n".join(lines) + "\n")
    if a.csv:
        with open(a.csv, "w", newline="") as f:
            w = csv.DictWriter(f, fieldnames=list(runs[0]))
            w.writeheader()
            w.writerows(runs)
        print(f"wrote {len(runs)} runs to {a.csv}")


if __name__ == "__main__":
    main()
