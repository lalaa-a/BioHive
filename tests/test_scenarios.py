"""Scenario tests (spec §14, §16.3, §17): the agents end to end in mode A. Every run must finish with
zero invariant violations and zero contract errors on the bus."""
import json

import pytest

from biohive_contracts import Config, Event
from biohive_sim.scenarios import SCENARIOS


def clean(sim):
    assert sim.monitor.violations == [], sim.monitor.violations[:3]
    assert sim.bus.errors == []


def statuses(sim):
    """Order statuses. READY_FOR_DISPATCH and DISPATCHED both read DONE: a packed order leaves staging
    dispatch_after_s later, so a long run ends with early orders already dispatched."""
    done = ("READY_FOR_DISPATCH", "DISPATCHED")
    return {r["order_id"]: "DONE" if r["status"] in done else r["status"]
            for r in sim.db.all("SELECT order_id, status FROM orders")}


def test_scenario_1_multi_zone_order():
    sim = SCENARIOS["happy"](seed=1)
    clean(sim)
    assert statuses(sim) == {"ORD-1024": "DONE"}
    assert sorted(r["owner_zone"] for r in sim.db.all("SELECT owner_zone FROM tasks")) == ["A", "C", "D"]
    assert sim.bus.count(Event.FULFILMENT_COMPLETE) == 1
    # every assignment is explained
    assert all(r.options and r.chosen for r in sim.log.records if r.type.value == "ASSIGN")


def test_scenario_2_workload_spike_cooperation():
    sim = SCENARIOS["workload-spike"](seed=1)
    clean(sim)
    assert set(statuses(sim).values()) == {"DONE"}
    assert sim.bus.count(Event.WORKLOAD_SPIKE) >= 1
    assert sim.bus.count(Event.TASK_ADVERTISEMENT) > 0 and sim.bus.count(Event.TASK_BID) > 0
    assert sim.bus.count(Event.WORKER_LOANED) > 0
    # the coordinator never chose a worker (rule 2)
    assert not [r for r in sim.log.records if r.agent == "global-coordinator" and r.type.value == "ASSIGN"]


def test_cooperation_beats_no_cooperation_in_a_spike():
    bio = SCENARIOS["workload-spike"](seed=4).kpis()
    b3 = SCENARIOS["workload-spike"](seed=4, controller="B3_NO_COOP").kpis()
    assert bio["order_time_mean_s"] < b3["order_time_mean_s"]
    assert bio["on_time_rate"] >= b3["on_time_rate"]


def test_scenario_3_congestion_signal_with_hysteresis():
    sim = SCENARIOS["congestion"](seed=1)
    clean(sim)
    on = [e for e in sim.bus.events(Event.CONGESTION) if e.env.payload["aisle"] == "C-04"]
    off = [e for e in sim.bus.events(Event.CONGESTION_CLEARED) if e.env.payload["aisle"] == "C-04"]
    # one activation (refreshes before the TTL re-send the SAME signal_id, 06 S3) and one clearing
    assert len({e.env.payload["signal_id"] for e in on}) == 1 and len(off) == 1
    assert off[0].env.payload["clears_signal_id"] == on[0].env.payload["signal_id"]
    assert on[0].env.payload["field"] >= 0.85 and off[0].env.payload["field"] <= 0.60
    assert off[0].t - on[0].t >= 10                            # dwell time respected
    assert set(statuses(sim).values()) == {"DONE"}


def test_scenario_4_worker_failure():
    sim = SCENARIOS["worker-failure"](seed=1)
    clean(sim)
    assert statuses(sim) == {"ORD-1024": "DONE"}
    assert sim.bus.count(Event.WORKER_OFFLINE) >= 1
    hist = sim.db.all("SELECT * FROM task_history WHERE task_id = 'TASK-501' AND reason IN ('WORKER_OFFLINE','LEASE_EXPIRED')")
    assert hist, "the task must have been taken back from the lost worker"
    assert sim.holder_of("TASK-501") != sim.victim or sim.ledger.task("TASK-501")["state"] == "COMPLETED"


def test_lease_expiry_excludes_silent_workers():
    sim = SCENARIOS["lease-expiry"](seed=1)
    clean(sim)
    assert statuses(sim) == {"ORD-1024": "DONE"}
    expired = {e.env.payload["worker_id"] for e in sim.bus.events(Event.LEASE_EXPIRED)}
    assert expired and expired <= {"W1", "R1", "R2"}
    # no silent worker was awarded the same task twice
    awards = [(e.env.payload["task_id"], e.env.payload["worker_id"]) for e in sim.bus.events(Event.AWARD)]
    assert len(awards) == len(set(awards))


def test_stock_conflict_never_oversells():
    sim = SCENARIOS["stock-conflict"](seed=1)
    clean(sim)
    assert [ok for ok, _ in sim.results] == [True, True, False]
    assert sorted(statuses(sim).values()) == ["DONE", "DONE", "REJECTED"]


def test_scenario_5_coordinator_failure_keeps_owned_work_running():
    sim = SCENARIOS["coordinator-failure"](seed=1)
    clean(sim)
    modes = [e.env.payload["mode"] for e in sim.bus.events(Event.ZONE_MODE_CHANGED)]
    assert "AUTONOMOUS" in modes and "NORMAL" in modes
    # resilience R: eligible tasks (owned at failure) completed during the outage
    done = sim.db.scalar(
        f"SELECT COUNT(*) FROM task_history WHERE to_state = 'COMPLETED' AND sim_time <= ? AND task_id IN "
        f"({','.join('?' * len(sim.eligible_at_failure))})", (sim.outage_end, *sim.eligible_at_failure))
    assert done / len(sim.eligible_at_failure) >= 0.95
    # orders that arrived during the outage waited as RESERVED and were planned after recovery
    planned = sim.db.all("SELECT h.order_id, MIN(h.sim_time) AS t FROM order_status_history h WHERE h.status = 'PLANNED' "
                         "AND h.order_id LIKE 'ORD-23%' GROUP BY h.order_id")
    assert planned and all(p["t"] >= sim.outage_end for p in planned)
    assert set(statuses(sim).values()) == {"DONE"}


def test_zone_failure_custody():
    sim = SCENARIOS["zone-failure"](seed=1)
    clean(sim)
    custody = [r for r in sim.log.records if r.type.value == "CUSTODY"]
    assert custody and custody[0].agent == "zone-agent-A" and custody[0].sim_time >= 30
    assert set(statuses(sim).values()) == {"DONE"}


def test_short_pick_is_handled_automatically():
    sim = SCENARIOS["short-pick"](seed=1)
    clean(sim)
    sp = sim.bus.events(Event.SHORT_PICK)
    assert len(sp) == 1 and sp[0].env.payload["new_task_id"]
    assert statuses(sim) == {"ORD-1024": "DONE"}
    assert sim.db.scalar("SELECT state FROM tasks WHERE task_type = 'CYCLE_COUNT'") == "COMPLETED"


def test_cancellation_returns_stock():
    sim = SCENARIOS["cancellation"](seed=1)
    clean(sim)
    assert statuses(sim) == {"ORD-1024": "CANCELLED"}
    assert sim.returns
    assert sim.db.scalar("SELECT COALESCE(SUM(on_hand), 0) FROM inventory WHERE location_id = 'STAGING-01' "
                         "OR location_id LIKE 'TOTE-%'") == 0
    assert sim.db.scalar("SELECT SUM(reserved) FROM inventory") == 0


def test_database_outage_facts_are_replayed():
    sim = SCENARIOS["database-down"](seed=1)
    clean(sim)
    assert statuses(sim) == {"ORD-1024": "DONE"}
    modes = [e.env.payload["mode"] for e in sim.bus.events(Event.ZONE_MODE_CHANGED)]
    assert "DEGRADED" in modes
    stats = [r.stats for r in sim.resources.values()]
    assert sum(s["facts_queued"] for s in stats) >= 1
    assert sum(s["facts_replayed"] for s in stats) == sum(s["facts_queued"] for s in stats)
    assert sim.kpis()["lease_expiries"] == 0                    # the outage was not blamed on workers


def test_message_loss_still_completes_every_order():
    sim = SCENARIOS["message-loss"](seed=1, loss=0.2)
    clean(sim)
    assert sum(e.dropped for e in sim.bus.log) > 0
    assert set(statuses(sim).values()) <= {"DONE", "REJECTED"}


@pytest.mark.parametrize("controller", ["B1_GREEDY", "B2_OPTIMIZER", "B3_NO_COOP"])
def test_baselines_run_the_same_scenario_cleanly(controller):
    sim = SCENARIOS["workload-spike"](seed=2, controller=controller)
    clean(sim)
    assert set(statuses(sim).values()) == {"DONE"}
    if controller != "B3_NO_COOP":
        assert sim.bus.count(Event.TASK_ADVERTISEMENT) == 0     # zones are execution-only


def test_same_seed_same_run():
    a = SCENARIOS["workload-spike"](seed=7)
    b = SCENARIOS["workload-spike"](seed=7)
    sig = lambda s: [(e.t, e.env.event.value, e.env.sender, e.env.payload.get("task_id"), e.env.payload.get("worker_id"))
                     for e in s.bus.log if e.env.event not in (Event.DECISION_RECORD,)]
    assert sig(a) == sig(b)
    assert json.dumps(a.kpis(), sort_keys=True) == json.dumps(b.kpis(), sort_keys=True)   # NaN-safe comparison
    # decisions too (ids, choices, reasons): the bandit and every tie-break use seeded randomness only
    dec = lambda s: [(r.decision_id, r.type.value, r.chosen, r.reason) for r in s.log.records]
    assert dec(a) == dec(b)


@pytest.mark.slow
@pytest.mark.parametrize("seed", range(10, 20))
def test_random_load_many_seeds_no_violations(seed):
    sim = SCENARIOS["random-load"](seed=seed, orders=20)
    clean(sim)
    assert set(statuses(sim).values()) <= {"DONE", "REJECTED"}


@pytest.mark.postgres
@pytest.mark.parametrize("name", ["happy", "workload-spike", "cancellation"])
def test_scenarios_on_postgres(name):
    import os
    url = os.environ.get("BIOHIVE_PG_URL")
    if not url:
        pytest.skip("set BIOHIVE_PG_URL to run on PostgreSQL")
    sim = SCENARIOS[name](seed=1, db_url=url)
    clean(sim)
    assert set(statuses(sim).values()) <= {"DONE", "CANCELLED"}


# ---------------------------------------------------------------- Member 1 scenarios
def test_predictable_wave_preemptive_loan_arrives_before_the_wave():
    sim = SCENARIOS["predictable-wave"](seed=1)
    clean(sim)
    assert set(statuses(sim).values()) == {"DONE"}
    waves = sim.wave_starts
    loans = [e for e in sim.bus.events(Event.WORKER_LOANED) if e.env.payload["preemptive"]]
    early = []
    for e in loans:                                         # started between waves, ahead of the next one
        nxt = [w for w in waves if w > e.t]
        if nxt and e.t > max(w for w in waves if w <= e.t) + 60:
            early.append((e, nxt[0]))
    assert early, [e.t for e in loans]
    e, wave = early[0]
    wid = e.env.payload["worker_id"]
    at_c = [s for s in sim.bus.events(Event.WORKER_STATUS)
            if s.env.payload["worker_id"] == wid and s.env.payload["zone"] == "C" and e.t <= s.t < wave]
    assert at_c                                              # it reports for zone C before the wave
    decisions = [r for r in sim.log.records if r.type.value == "LOAN" and r.reason.startswith("offer")]
    assert decisions and "forecast load_300" in decisions[0].reason
    off = SCENARIOS["predictable-wave"](seed=1, config=Config(overrides={"preemptive_loans": False}))
    clean(off)
    assert off.kpis()["loans_preemptive"] == 0


def test_urgent_preemption_takes_a_not_started_task():
    on = SCENARIOS["urgent-preemption"](seed=1)
    off = SCENARIOS["urgent-preemption"](seed=1, config=Config(overrides={"preemption": False}))
    clean(on)
    clean(off)
    rec = [r for r in on.log.records if r.type.value == "PREEMPT" and r.chosen]
    assert rec and "pre-empted" in rec[0].reason
    victim = rec[0].reason.split("pre-empted ")[1].split(" ")[0]
    hist = on.db.all("SELECT from_state, reason FROM task_history WHERE task_id = ? AND reason = 'PREEMPTED'", (victim,))
    assert hist and hist[0]["from_state"] in ("RESERVED", "ACCEPTED")         # never IN_PROGRESS
    urgent = lambda s: s.db.scalar("SELECT ready_sim - arrival_sim FROM orders WHERE order_id = ?", (s.urgent_order,))
    assert urgent(on) < urgent(off)
    assert on.kpis()["on_time_rate"] >= off.kpis()["on_time_rate"]
    assert set(statuses(on).values()) == {"DONE"}


def test_new_scenarios_run_clean():
    for name in ("noisy-congestion", "congestion-loops", "random-load-multiline"):
        sim = SCENARIOS[name](seed=2)
        clean(sim)
        assert set(statuses(sim).values()) == {"DONE"}, name


# ---------------------------------------------------------------- Member 1 acceptance criteria (guide §4)
def test_z4_coordinator_forecast_view_is_never_older_than_one_second_after_a_spike():
    sim = SCENARIOS["workload-spike"](seed=1)
    clean(sim)
    spike = min(e.t for e in sim.bus.events(Event.WORKLOAD_SPIKE) if e.env.sender == "zone-agent-C")
    ups = [e.t for e in sim.bus.events(Event.FORECAST_UPDATE) if e.env.sender == "zone-agent-C" and e.t >= spike]
    assert ups[0] - spike <= sim.cfg["tick_s"]                       # sent in the tick of the change
    assert max(b - a for a, b in zip(ups, ups[1:])) <= 1.0           # and then at least every second


def test_a7_exclusions_are_used_and_dropped_when_their_task_ends():
    sim = SCENARIOS["lease-expiry"](seed=1)
    clean(sim)
    assert any(o.constraint == "EXCLUDED" for r in sim.log.records for o in (r.removed or []))
    assert all(not za.exclude for za in sim.zones.values())          # bounded: nothing kept for finished tasks


def test_l2_eta_error_falls_after_ten_minutes_of_learning():
    """Measured on tasks in wide aisles. In a narrow aisle (one mover at a time, 08) the wait at the gate
    depends on who else arrives and on the yield order, which no learned overhead predicts; those tasks
    have their own overhead estimate, and their error is reported in docs/decisions.md, not tested here."""
    early, late = [], []
    for seed in (1, 2):
        sim = SCENARIOS["random-load"](seed=seed, orders=150)       # about 15 sim-minutes
        clean(sim)
        for r in sim.db.all("SELECT d.payload, d.actual_finish_sim, d.sim_time AS sim_time, t.graph_node FROM decision_records d "
                            "JOIN tasks t ON t.task_id = d.subject WHERE d.actual_finish_sim IS NOT NULL "
                            "AND d.type IN ('ASSIGN','AWARD','PREEMPT')"):
            if r["graph_node"] in sim.world.narrow:
                continue
            p = json.loads(r["payload"]).get("predicted_finish_sim")
            if p is not None:
                (early if r["sim_time"] < 600 else late).append(abs(p - r["actual_finish_sim"]))
    assert len(late) > 50 and sum(late) / len(late) < sum(early) / len(early)


def test_a2_batching_cuts_travel_per_unit_by_15_percent_on_multiline_orders():
    on, off = [], []
    for seed in (1, 2, 3):
        a = SCENARIOS["random-load-multiline"](seed=seed)
        b = SCENARIOS["random-load-multiline"](seed=seed, config=Config(overrides={"batching": False}))
        clean(a)
        ka, kb = a.kpis(), b.kpis()
        assert ka["on_time_rate"] >= kb["on_time_rate"]
        on.append(ka["travel_m_per_unit"])
        off.append(kb["travel_m_per_unit"])
    assert sum(on) / len(on) <= 0.85 * sum(off) / len(off)
