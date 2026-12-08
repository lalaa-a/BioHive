"""Safety stop (spec 16, rule 6): per-target retained topics, the ledger as the authority, agents that obey.

Runs on SQLite; the ledger tests also run on PostgreSQL when BIOHIVE_PG_URL is set (fixture from test_ledger)."""
import pytest

from biohive_contracts import Event, make_envelope, route, topics
from biohive_contracts.enums import SafetyScope
from biohive_contracts.models import SafetyCommand
from biohive_core.ledger import Rejected
from biohive_sim.bus import InMemoryBus
from biohive_sim.clock import SimClock
from biohive_sim.scenarios import ORD_1024, SCENARIOS
from biohive_sim.sim import Simulation

from test_ledger import L, plan, run_task  # noqa: F401  (L is the SQLite / PostgreSQL ledger fixture)


def _cmd(scope, target=None, reason="TEST"):
    return SafetyCommand(scope=SafetyScope(scope), target=target, reason=reason)


# ------------------------------------------------------------------ contract
def test_each_stop_target_has_its_own_retained_topic_and_a_clear_replaces_only_its_stop():
    stop_c04 = make_envelope(Event.SAFETY_STOP, "dashboard", sim_time=0.0, payload=_cmd("AISLE", "C-04"))
    stop_a = make_envelope(Event.SAFETY_STOP, "dashboard", sim_time=0.0, payload=_cmd("ZONE", "A"))
    clear_c04 = make_envelope(Event.SAFETY_CLEAR, "dashboard", sim_time=0.0, payload=_cmd("AISLE", "C-04"))
    everything = make_envelope(Event.SAFETY_STOP, "dashboard", sim_time=0.0, payload=_cmd("ALL"))
    t1, qos, retain = route(stop_c04)
    assert (t1, qos, retain) == ("biohive/safety/AISLE-C-04", 1, True)
    assert route(stop_a)[0] == "biohive/safety/ZONE-A" != t1
    assert route(clear_c04)[0] == t1 and route(clear_c04)[2]
    assert route(everything)[0] == "biohive/safety/ALL-all"
    assert topics.ttl_for(Event.SAFETY_STOP) >= 30 * 86400      # stays until cleared, not one hour


def test_a_late_subscriber_receives_every_active_stop():
    clock = SimClock()
    bus = InMemoryBus(clock)
    for env in (make_envelope(Event.SAFETY_STOP, "dashboard", sim_time=0.0, payload=_cmd("AISLE", "C-04")),
                make_envelope(Event.SAFETY_STOP, "dashboard", sim_time=0.0, payload=_cmd("ZONE", "A")),
                make_envelope(Event.SAFETY_STOP, "dashboard", sim_time=0.0, payload=_cmd("ZONE", "B")),
                make_envelope(Event.SAFETY_CLEAR, "dashboard", sim_time=0.0, payload=_cmd("ZONE", "B"))):
        bus.publish(env)
    bus.pump()
    got = []
    bus.subscribe(topics.ALL_SAFETY, lambda topic, wire: got.append(topic))
    bus.pump()
    assert sorted(got) == ["biohive/safety/AISLE-C-04", "biohive/safety/ZONE-A", "biohive/safety/ZONE-B"]


# ------------------------------------------------------------------ ledger (authority)
def _first(L, zone):
    return next(t for t in L.open_tasks() if t["owner_zone"] == zone)


def _worker(L, zone, skip=()):
    return L.db.scalar("SELECT worker_id FROM worker_status WHERE zone_id = ? AND active_task_id IS NULL "
                       "AND worker_id NOT IN ('" + "','".join(skip) + "') ORDER BY worker_id", (zone,))


def test_a_stop_refuses_reservations_it_covers_and_only_those(L):
    plan(L, lines=(("SKU-101", 2), ("SKU-205", 1)))
    a, c = _first(L, "A"), _first(L, "C")
    L.safety_stop("ZONE", "C", "SPILL", 1.0)
    with pytest.raises(Rejected, match="SAFETY_STOP ZONE-C"):
        L.reserve_task(c["task_id"], _worker(L, "C"), "C", c["version"], 1.0)
    wa = _worker(L, "A")
    L.reserve_task(a["task_id"], wa, "A", a["version"], 1.0)            # zone A is not covered
    L.safety_clear("ZONE", "C", 2.0)
    L.safety_stop("RESOURCE", wa, "WORKER_ALARM", 2.0)
    with pytest.raises(Rejected, match="SAFETY_STOP RESOURCE-"):
        L.reserve_next(c["task_id"], wa, None, L.task(c["task_id"])["version"], 2.0)


def test_stop_holds_leased_work_pauses_the_lease_and_clear_resumes_it(L):
    plan(L, lines=(("SKU-101", 2),))
    t = _first(L, "A")
    w = _worker(L, "A")
    run_task(L, t, w, "A", now=1.0)                                    # IN_PROGRESS, lease to 31
    held = L.safety_stop("AISLE", t["graph_node"], "SENSOR", 5.0)
    row = L.task(t["task_id"])
    assert held == [t["task_id"]] and row["state"] == "ON_HOLD" and row["lease_paused_s"] == pytest.approx(26.0)
    assert L.expire_leases(500.0) == [] and L.task(t["task_id"])["state"] == "ON_HOLD"   # no expiry while held
    assert L.safety_stop("AISLE", t["graph_node"], "SENSOR", 6.0) == []                 # idempotent
    assert L.safety_clear("AISLE", t["graph_node"], 600.0) == [t["task_id"]]
    row = L.task(t["task_id"])
    assert row["state"] == "IN_PROGRESS" and row["lease_expires_sim"] == pytest.approx(626.0)
    assert row["assigned_worker"] == w and row["reassign_count"] == 0


def test_overlapping_stops_clearing_one_keeps_the_hold(L):
    plan(L, lines=(("SKU-205", 1),))
    t = _first(L, "C")
    run_task(L, t, _worker(L, "C"), "C")
    L.safety_stop("ZONE", "C", "SPILL", 2.0)
    L.safety_stop("ALL", None, "FIRE_ALARM", 3.0)
    assert L.safety_clear("ZONE", "C", 4.0) == []
    assert L.task(t["task_id"])["state"] == "ON_HOLD"
    assert L.safety_clear("ALL", None, 5.0) == [t["task_id"]]
    assert [s["stop_key"] for s in L.active_stops()] == []


def test_a_task_reserved_before_the_stop_is_accepted_straight_into_on_hold(L):
    plan(L, lines=(("SKU-205", 1),))
    t = _first(L, "C")
    w = _worker(L, "C")
    rsv = L.reserve_task(t["task_id"], w, "C", t["version"], 1.0)    # reserved before the stop
    L.safety_stop("ZONE", "C", "SPILL", 2.0)
    L.accept(t["task_id"], rsv, w, "C", 3.0)                         # its CONFIRM arrives after
    row = L.task(t["task_id"])
    assert row["state"] == "ON_HOLD" and row["hold_return_state"] == "ACCEPTED"
    assert L.apply_safety(4.0) == ([], [])
    assert L.safety_clear("ZONE", "C", 5.0) == [t["task_id"]] and L.task(t["task_id"])["state"] == "ACCEPTED"


def test_a_stop_covers_the_zone_a_worker_stands_in(L):
    plan(L, lines=(("SKU-101", 2),))
    t = _first(L, "A")
    w = _worker(L, "A")
    run_task(L, t, w, "A")
    L.db.execute("UPDATE worker_status SET location_node = 'C-HUB' WHERE worker_id = ?", (w,))   # walking through C
    assert L.safety_stop("ZONE", "C", "SPILL", 2.0) == [t["task_id"]]


def test_cancelling_an_order_while_its_task_is_on_hold(L):
    plan(L, lines=(("SKU-101", 2),))
    t = _first(L, "A")
    w = _worker(L, "A")
    run_task(L, t, w, "A")
    L.safety_stop("ALL", None, "FIRE_ALARM", 2.0)
    L.cancel_order("ORD-1", 3.0)
    assert L.task(t["task_id"])["state"] == "CANCELLED"
    assert L.worker(w)["active_task_id"] is None
    assert L.safety_clear("ALL", None, 4.0) == []


# ------------------------------------------------------------------ agents
def test_zone_stop_halts_its_worker_while_other_zones_finish_and_nothing_expires():
    sim = Simulation(seed=3)
    sim.submit_order("ORD-1024", ORD_1024, "HIGH")
    sim.run_until(lambda: sim.db.scalar("SELECT COUNT(*) FROM tasks WHERE state = 'IN_PROGRESS'") > 0, timeout=60)
    c = sim.db.one("SELECT task_id, assigned_worker FROM tasks WHERE owner_zone = 'C'")
    picked = sim.db.scalar("SELECT picked_qty FROM tasks WHERE task_id = ?", (c["task_id"],))
    sim.safety_stop("ZONE", "C", "SPILL")
    sim.run(2)
    worker = sim.resources[c["assigned_worker"]]
    node = worker.node
    sim.run(88)
    states = sim.task_states("ORD-1024")
    assert states[c["task_id"]] == "ON_HOLD"
    assert sorted(s for t, s in states.items() if t != c["task_id"]) == ["COMPLETED", "COMPLETED"]
    assert worker.node == node and worker.status.value == "PAUSED"          # halted where it stood
    assert sim.db.scalar("SELECT picked_qty FROM tasks WHERE task_id = ?", (c["task_id"],)) == picked
    assert sim.db.scalar("SELECT status FROM worker_status WHERE worker_id = ?", (worker.id,)) == "PAUSED"
    sim.safety_clear("ZONE", "C", "CLEANED")
    sim.run_until(sim.all_orders_done, timeout=300)
    assert sim.order_status("ORD-1024") == "READY_FOR_DISPATCH"
    assert sim.db.scalar("SELECT COUNT(*) FROM task_history WHERE reason = 'LEASE_EXPIRED'") == 0
    assert sim.monitor.violations == [] and sim.bus.errors == []


def test_no_new_work_starts_in_a_stopped_zone_until_it_is_cleared():
    sim = Simulation(seed=1)
    sim.safety_stop("ALL", None, "FIRE_ALARM")
    sim.submit_order("ORD-1024", ORD_1024, "HIGH")
    sim.run(60)
    assert set(sim.task_states("ORD-1024").values()) == {"AVAILABLE"}
    assert all(r.status.value == "PAUSED" for r in sim.resources.values())
    sim.safety_clear("ALL", None, "ALL_CLEAR")
    sim.run_until(sim.all_orders_done, timeout=300)
    assert sim.order_status("ORD-1024") == "READY_FOR_DISPATCH"


def test_safety_stop_scenario_is_clean():
    sim = SCENARIOS["safety-stop"](seed=2)
    assert sim.order_status("ORD-1024") == "READY_FOR_DISPATCH"
    assert sim.monitor.violations == [] and sim.bus.errors == []


def _sim_with_c_task_in_progress(seed=3):
    sim = Simulation(seed=seed)
    sim.submit_order("ORD-1024", ORD_1024, "HIGH")
    sim.run_until(lambda: sim.db.scalar("SELECT COUNT(*) FROM tasks WHERE state = 'IN_PROGRESS'") > 0, timeout=60)
    return sim, sim.db.one("SELECT task_id, assigned_worker FROM tasks WHERE owner_zone = 'C'")


def test_a_clear_sent_while_the_safety_agent_is_down_is_applied_when_it_returns():
    sim, c = _sim_with_c_task_in_progress()
    sim.safety_stop("ZONE", "C", "SPILL")
    sim.run(5)
    assert sim.task_states()[c["task_id"]] == "ON_HOLD"
    sim.safety.crash()
    sim.safety_clear("ZONE", "C", "CLEANED")
    sim.run(30)
    assert sim.task_states()[c["task_id"]] == "ON_HOLD"             # nobody has told the database yet
    sim.safety.recover()
    sim.run_until(sim.all_orders_done, timeout=300)
    assert sim.ledger.active_stops() == [] and sim.order_status("ORD-1024") == "READY_FOR_DISPATCH"


def test_a_worker_that_was_down_through_a_stop_and_its_clear_works_again():
    sim, c = _sim_with_c_task_in_progress()
    worker = sim.resources[c["assigned_worker"]]
    sim.safety_stop("ZONE", "C", "SPILL")
    sim.run(3)
    worker.crash()
    sim.safety_clear("ZONE", "C", "CLEANED")
    sim.run(5)
    worker.recover()
    sim.run(10)
    assert worker.status.value != "PAUSED" and worker.halt_reason() is None


def test_a_worker_that_missed_the_stop_message_learns_it_from_the_database():
    sim, c = _sim_with_c_task_in_progress()
    worker = sim.resources[c["assigned_worker"]]
    sim.ledger.safety_stop("RESOURCE", worker.id, "ALARM", sim.clock.now())   # written, never published
    sim.run(8)
    assert worker.halt_reason() == f"RESOURCE-{worker.id}" and worker.status.value == "PAUSED"
    others = [r for r in sim.resources.values() if r is not worker]
    assert not any(r.status.value == "PAUSED" for r in others)          # a RESOURCE stop halts only that worker
