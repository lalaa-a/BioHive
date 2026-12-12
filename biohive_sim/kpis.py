"""KPI computation (component 21, spec §16.5). All times in sim seconds."""
from __future__ import annotations

import json
import statistics as st

from biohive_contracts import Event

TELEMETRY = {Event.WORKER_LOCATION, Event.MOVEMENT_INTENT, Event.DECISION_RECORD, Event.AGENT_HEARTBEAT,
             Event.RESOURCE_HEARTBEAT, Event.WORKER_STATUS, Event.ZONE_STATUS, Event.FORECAST_UPDATE}


def _pct(xs: list[float], q: float) -> float:
    if not xs:
        return float("nan")
    xs = sorted(xs)
    k = (len(xs) - 1) * q
    f, c = int(k), min(int(k) + 1, len(xs) - 1)
    return xs[f] + (xs[c] - xs[f]) * (k - f)


def compute(sim) -> dict:
    db = sim.db
    orders = db.all("SELECT order_id, arrival_sim, due_sim, ready_sim, status FROM orders WHERE status <> 'REJECTED'")
    done = [o for o in orders if o["ready_sim"] is not None]
    times = [o["ready_sim"] - o["arrival_sim"] for o in done]
    on_time = [o for o in done if o["due_sim"] is None or o["ready_sim"] <= o["due_sim"]]

    alloc = db.all("SELECT h.task_id, MIN(CASE WHEN h.to_state = 'AVAILABLE' THEN h.sim_time END) AS a, "
                   "MIN(CASE WHEN h.to_state = 'ACCEPTED' THEN h.sim_time END) AS b FROM task_history h "
                   "JOIN tasks t ON t.task_id = h.task_id WHERE t.task_type = 'PICKING' GROUP BY h.task_id")
    alloc_lat = [r["b"] - r["a"] for r in alloc if r["a"] is not None and r["b"] is not None]

    completed = db.scalar("SELECT COUNT(*) FROM tasks WHERE state = 'COMPLETED'") or 0
    msgs = [e for e in sim.bus.log if not e.dropped and e.env.event not in TELEMETRY]

    levels = [r.level.value for r in sim.log.records]
    autonomy = sum(l in ("L0", "L1") for l in levels) / len(levels) if levels else float("nan")

    pred = db.all("SELECT payload, actual_finish_sim, sim_time FROM decision_records WHERE actual_finish_sim IS NOT NULL "
                  "AND type IN ('ASSIGN','AWARD','PREEMPT')")
    errs, errs_early = [], []
    for r in pred:
        p = json.loads(r["payload"]).get("predicted_finish_sim")
        if p is not None:
            errs.append(abs(r["actual_finish_sim"] - p))
            if r["sim_time"] <= 300:
                errs_early.append(abs(r["actual_finish_sim"] - p))

    horizon = max(1.0, sim.clock.now())
    util = [r.busy_s / horizon for r in sim.resources.values()]
    zone_means = [st.mean(z.load_samples) if z.load_samples else 0.0 for z in sim.zones.values()]
    cv = (st.pstdev(zone_means) / st.mean(zone_means)) if zone_means and st.mean(zone_means) > 0 else 0.0

    extra = _member1(sim, db, completed)
    return {
        "orders": len(orders),
        "orders_ready": len(done),
        "order_time_mean_s": round(st.mean(times), 2) if times else float("nan"),
        "order_time_p50_s": round(_pct(times, 0.5), 2),
        "order_time_p95_s": round(_pct(times, 0.95), 2),
        "on_time_rate": round(len(on_time) / len(done), 4) if done else float("nan"),
        "allocation_latency_mean_s": round(st.mean(alloc_lat), 2) if alloc_lat else float("nan"),
        "tasks_completed": completed,
        "messages_per_task": round(len(msgs) / completed, 2) if completed else float("nan"),
        "autonomy_share": round(autonomy, 4),
        "eta_mae_s": round(st.mean(errs), 2) if errs else float("nan"),
        "utilization_mean": round(st.mean(util), 4) if util else 0.0,
        "zone_load_cv": round(cv, 4),
        "advertisements": sim.bus.count(Event.TASK_ADVERTISEMENT),
        "bids": sim.bus.count(Event.TASK_BID),
        "loans": sim.bus.count(Event.WORKER_LOANED),
        "lease_expiries": sim.bus.count(Event.LEASE_EXPIRED),
        "invariant_violations": len(sim.monitor.violations),
        "contract_errors": len(sim.bus.errors),
        "eta_mae_first5_s": round(st.mean(errs_early), 2) if errs_early else float("nan"),
        **extra,
    }


def _mean(xs: list[float]) -> float:
    return round(st.mean(xs), 4) if xs else float("nan")


def forecast_errors(sim, horizon: float = 60.0) -> tuple[float, float]:
    """|load_60(t) - load_now(t + 60)| over zones and times: (queue model or configured, v2.0 linear)."""
    model, linear = [], []
    for z in sim.zones.values():
        actual = {round(t): now for t, now, _, _ in z.forecast_log}
        for t, _, l60, lin in z.forecast_log:
            a = actual.get(round(t + horizon))
            if a is not None:
                model.append(abs(l60 - a))
                linear.append(abs(lin - a))
    return _mean(model), _mean(linear)


def _member1(sim, db, completed: int) -> dict:
    """KPIs for the Member 1 mechanisms (signals, allocation, learning)."""
    outs = [(r["type"], json.loads(r["outcome"])) for r in db.all(
        "SELECT type, outcome FROM decision_records WHERE outcome IS NOT NULL AND type IN ('ADVERTISE','SIGNAL')")]
    ads = [o for t, o in outs if t == "ADVERTISE"]
    sig = [o["active_s"] for t, o in outs if t == "SIGNAL" and "active_s" in o]
    cong = [e for e in sim.bus.log if not e.dropped and e.env.event == Event.CONGESTION and e.env.payload.get("aisle")]
    units = db.scalar("SELECT COALESCE(SUM(quantity), 0) FROM tasks WHERE state = 'COMPLETED' AND task_type = 'PICKING'") or 0
    urgent = db.all("SELECT ready_sim - arrival_sim AS d FROM orders WHERE priority = 'URGENT' AND ready_sim IS NOT NULL")
    wait_c = db.all("SELECT h.task_id, MIN(CASE WHEN h.to_state = 'AVAILABLE' THEN h.sim_time END) AS a, "
                    "MIN(CASE WHEN h.to_state = 'ACCEPTED' THEN h.sim_time END) AS b FROM task_history h "
                    "JOIN tasks t ON t.task_id = h.task_id WHERE t.task_type = 'PICKING' AND t.owner_zone = 'C' "
                    "GROUP BY h.task_id")
    mae, mae_lin = forecast_errors(sim)
    zs = sim.zones.values()
    reg = getattr(sim, "registry", None)
    return {
        "forecast_mae_60": mae,
        "forecast_mae_60_linear": mae_lin,
        "ads_with_bid_share": _mean([1.0 if a.get("bids", 0) >= 1 else 0.0 for a in ads]),
        "ads_per_task": round(sim.bus.count(Event.TASK_ADVERTISEMENT) / completed, 4) if completed else float("nan"),
        "ads_suppressed": sum(z.stats["ads_suppressed"] for z in zs),
        "bids_suppressed": sum(z.stats["bid_suppressed"] for z in zs),
        "signal_duration_mean_s": _mean(sig),
        "congestion_activations": len({e.env.payload["signal_id"] for e in cong}),
        "congestion_messages": len(cong),
        "travel_m_per_unit": round(sum(r.dist_m for r in sim.resources.values()) / units, 3) if units else float("nan"),
        "batches": sum(z.stats["batches"] for z in zs),
        "preemptions": sum(z.stats["preemptions"] for z in zs),
        "urgent_order_time_s": _mean([r["d"] for r in urgent]),
        "wait_C_mean_s": _mean([r["b"] - r["a"] for r in wait_c if r["a"] is not None and r["b"] is not None]),
        "help_given": sum(z.cnet.help_given for z in zs),
        "loans_preemptive": db.scalar("SELECT COUNT(*) FROM worker_loans WHERE preemptive = 1") or 0,
        "margin_changes": len(reg.changes("advertise_margin_s")) if reg is not None else 0,
        "theta_changes": len(reg.changes("theta:")) if reg is not None else 0,
        "yields": sum(r.stats["yields"] for r in sim.resources.values()),
        "slot_waits": sum(r.stats["slot_waits"] for r in sim.resources.values()),
        "slot_wait_s": round(sum(r.stats["slot_wait_s"] for r in sim.resources.values()), 2),
        "deadlocks_resolved": sum(r.stats["deadlocks_resolved"] for r in sim.resources.values()),
    }
