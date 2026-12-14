"""Movement coordination (component 08): route cost, space-time reservations, the gate and its yield order,
deadlock back-off, liveness, re-planning, intents, invariant 5, and packing / dispatch end to end (23)."""
from biohive_contracts import Config, Event
from biohive_sim.movement import mover_priority
from biohive_sim.resource_agent import RETURN, TRAVEL
from biohive_sim.scenarios import SCENARIOS, C_SKUS
from biohive_sim.sim import Simulation

LOOPS = {"layout": "loops"}


def clean(sim):
    assert sim.monitor.violations == [], sim.monitor.violations[:3]
    assert sim.bus.errors == []


def statuses(sim):
    return {r["order_id"]: r["status"] for r in sim.db.all("SELECT order_id, status FROM orders")}


# ---------------------------------------------------------------- route cost alpha L + beta G + gamma K
def test_route_cost_weighs_collision_risk_on_narrow_edges():
    risky = Simulation(seed=1, config=Config(overrides={**LOOPS, "route_gamma": 0.0})).world
    safe = Simulation(seed=1, config=Config(overrides=LOOPS)).world             # gamma 2: narrow edges cost 3x
    assert risky.route("A-HUB", "A-04")[0] == ["A-HUB", "A-04"]                 # 24 m, all of it narrow
    assert safe.route("A-HUB", "A-04")[0] == ["A-HUB", "A-02", "A-03", "A-04"]  # 28 m of wide aisle
    L, G, K = safe.path_terms(["A-HUB", "A-04"])
    assert (L, G, K) == (24.0, 0.0, 24.0) and safe.path_cost(["A-HUB", "A-04"]) == 72.0
    assert "A-04" in safe.narrow and safe.passing["A-04"] == "A-04-P"


def test_star_layout_routes_are_unchanged_by_the_risk_term():
    w = Simulation(seed=1).world
    assert w.route("A-HUB", "C-04")[0] == ["A-HUB", "C-HUB", "C-04"]


# ---------------------------------------------------------------- reservation table
def test_yield_order_urgent_then_humans_before_robots_then_lower_id():
    tr = Simulation(seed=1).world.traffic
    robot, human = mover_priority("R3", True, False), mover_priority("W8", False, False)
    tr.enter("W7", "C-04", 50.0)
    tr.wait("R3", "C-04", 0.0, robot)
    tr.wait("W8", "C-04", 0.0, human)
    assert tr.can_enter("W8", "C-04", 1.0, 5.0, human) == (False, ["W7"])    # narrow aisle: one mover
    tr.release("W7", "C-04")
    assert not tr.can_enter("R3", "C-04", 1.0, 5.0, robot)[0]                # robots yield to humans
    assert tr.can_enter("W8", "C-04", 1.0, 5.0, human)[0]
    urgent_robot = mover_priority("R3", True, True)
    tr.wait("R3", "C-04", 0.0, urgent_robot)
    assert tr.can_enter("R3", "C-04", 1.0, 5.0, urgent_robot)[0]             # URGENT work goes first
    assert mover_priority("W2", False, False) < mover_priority("W10", False, False)


def test_bookings_plan_waits_and_a_higher_priority_mover_bumps_a_lower_one():
    tr = Simulation(seed=1).world.traffic
    w9, r3, urgent = mover_priority("W9", False, False), mover_priority("R3", True, False), mover_priority("W10", False, True)
    assert tr.book("W9", "C-04", 4.0, 14.0, w9, now=0.0) == 4.0
    assert tr.book("R3", "C-04", 6.0, 10.0, r3, now=0.0) == 14.0             # planned wait until W9 is out
    assert tr.book("W10", "C-04", 2.0, 8.0, urgent, now=0.0) == 2.0           # URGENT overbooks W9
    assert "W9" in tr.bumped and not tr.booked("W9", "C-04")
    assert tr.expected_wait("C-04", 3.0, 5.0) == 5.0                          # from the table: free at 8 s
    tr.enter("GHOST", "B-04", 1e9)                                           # B-04 never frees up
    assert tr.book("W11", "B-04", 0.0, 5.0, mover_priority("W11", False, False), now=0.0) is None   # past the horizon


def test_invariant_5_flags_an_overfull_aisle_and_a_mover_without_a_slot():
    sim = Simulation(seed=1)
    tr = sim.world.traffic
    tr.report("W1", "A-04", None)
    assert tr.violations() == ["W1 in A-04 without a reservation"]
    tr.enter("W1", "A-04", 10.0)
    tr.enter("W2", "A-04", 10.0)
    assert any("2 movers > capacity 1" in v for v in tr.violations())
    sim.monitor.check(1.0)
    assert sim.monitor.violations and sim.monitor.violations[0][1] == "5_no_two_movers_in_one_slot"


# ---------------------------------------------------------------- agents on the floor
def test_a_narrow_aisle_never_holds_two_movers_and_everyone_gets_through():
    sim = Simulation(seed=1)
    for i in range(4):
        sim.submit_order(f"ORD-{700 + i}", [("SKU-340", 1)], "NORMAL", prefer_zones=["C"])  # C-04 is narrow
    most = 0
    for _ in range(400):
        sim.step()
        most = max(most, len(sim.world.traffic.holders("C-04")))
        if sim.all_orders_done():
            break
    clean(sim)
    assert sim.all_orders_done() and most == 1
    assert sum(r.stats["gate_wait_ticks"] for r in sim.resources.values()) > 0


def _place(sim, wid, node, path):
    r = sim.resources[wid]
    r.node, r.path, r.phase = node, list(path), RETURN
    sim.world.enter(wid, node)
    sim.world.traffic.enter(wid, node, 1e9)
    return r


def test_deadlock_is_found_and_the_lowest_priority_mover_backs_off():
    sim = Simulation(seed=1, config=Config(overrides=LOOPS))
    sim.world.traffic.cap_override["A-03"] = 1                                # two one-mover aisles, face to face
    w1 = _place(sim, "W1", "A-03", ["A-04", "A-HUB"])
    w2 = _place(sim, "W2", "A-04", ["A-03", "A-HUB"])
    ok = sim.run_until(lambda: w1.node == "A-HUB" and w2.node == "A-HUB" and not w1.path and not w2.path, timeout=120)
    clean(sim)
    assert ok
    resolved = [e for e in sim.bus.events(Event.DEADLOCK_RESOLVED)]
    assert len(resolved) == 1 and resolved[0].env.sender == "resource-W2"       # W2: higher ID, lower priority
    assert resolved[0].env.payload["worker_ids"] == ["W2", "W1"]
    assert [r for r in sim.log.records if r.agent == "resource-W2" and r.type.value == "REROUTE"]
    assert any(e.env.payload["reason"] == "DEADLOCK" for e in sim.bus.events(Event.ROUTE_UPDATE)
               if e.env.payload["worker_id"] == "W2")


def test_a_mover_stuck_at_a_full_aisle_escalates_after_stop_escalate_s():
    sim = Simulation(seed=1)
    sim.world.traffic.enter("GHOST", "C-04", 1e9)                             # something never leaves C-04
    r = _place(sim, "W7", "C-HUB", ["C-04"])
    sim.run(15)
    stopped = [e for e in sim.bus.events(Event.MOVEMENT_ALERT) if e.env.payload["kind"] == "STOPPED"]
    assert len(stopped) == 1 and stopped[0].env.payload["worker_ids"] == ["W7", "GHOST"]
    assert r.node == "C-HUB" and r.stats["refreshes"] == 1 and r.stats["escalations"] == 1


def test_replan_only_when_the_route_cost_changes_by_more_than_the_threshold():
    for penalty, expect in ((3.0, ["A-02", "A-03", "A-04"]), (5.0, ["A-04"])):
        sim = Simulation(seed=1, config=Config(overrides={**LOOPS, "congestion_edge_penalty": penalty}))
        r = _place(sim, "W1", "A-HUB", [])
        r.path, r.phase = ["A-02", "A-03", "A-04"], TRAVEL
        r.congested, r._replan = {"A-03"}, "CONGESTION"
        r._maybe_replan()                     # 28 m + 12 m x penalty against 72 for the narrow way, 15 % threshold
        assert r.path == expect, penalty


def test_routes_and_intents_are_published_and_kept_out_of_messages_per_task():
    sim = SCENARIOS["happy"](seed=1)
    clean(sim)
    routes = sim.bus.events(Event.ROUTE_UPDATE)
    assert routes and sim.bus.count(Event.MOVEMENT_INTENT) > 0
    first = routes[0].env.payload
    assert first["reason"] == "INITIAL" and first["path"][0].endswith("-HUB") and first["time_s"] > 0
    assert first["cost"] >= first["distance_m"] / 1.5
    assert sim.kpis()["invariant_violations"] == 0


def test_turning_back_on_an_edge_beats_walking_on_to_its_end():
    sim = Simulation(seed=1)
    r = _place(sim, "W7", "C-01", [])
    sim.world.traffic.keep_only("W7", set())
    r.path, r.phase = ["C-HUB"], RETURN
    assert r._gate("C-HUB")
    r.edge_progress = 2.0                                                      # 2 m out of C-01's 12 m edge
    r._route_to("C-01")
    assert r.node == "C-HUB" and r.path == ["C-01"] and r.edge_progress == 10.0 and r.stats["turned_back"] == 1


# ---------------------------------------------------------------- packing and dispatch (23)
def test_orders_are_packed_at_limited_stations_then_dispatched():
    sim = Simulation(seed=1)
    for i in range(6):
        sim.submit_order(f"ORD-{800 + i}", [(C_SKUS[i % 4], 1)], "NORMAL")
    busiest = 0
    for _ in range(900):
        sim.step()
        busiest = max(busiest, len(sim.ledger.stations_in_use()))
        if set(statuses(sim).values()) == {"DISPATCHED"}:
            break
    clean(sim)
    assert set(statuses(sim).values()) == {"DISPATCHED"} and busiest <= sim.cfg["pack_stations"]
    for o in sim.db.all("SELECT order_id, ready_sim, dispatched_sim FROM orders"):
        packing = sim.db.scalar("SELECT sim_time FROM order_status_history WHERE order_id = ? AND status = 'PACKING'",
                                (o["order_id"],))
        assert o["ready_sim"] - packing == sim.cfg["pack_time_s"]
        assert o["dispatched_sim"] - o["ready_sim"] == sim.cfg["dispatch_after_s"]
    assert sim.db.scalar("SELECT COALESCE(SUM(on_hand), 0) FROM inventory WHERE location_id = 'STAGING-01'") == 0
    assert sim.db.scalar("SELECT COUNT(*) FROM inventory_transactions WHERE txn_type = 'DISPATCH'") == 6
    assert sim.core.pack_refusals == {}


def test_zero_pack_time_makes_an_order_ready_when_its_picks_are_done():
    sim = SCENARIOS["happy"](seed=1, config=Config(overrides={"pack_time_s": 0.0}))
    clean(sim)
    times = {r["status"]: r["sim_time"] for r in sim.db.all(
        "SELECT status, sim_time FROM order_status_history WHERE order_id = 'ORD-1024'")}
    assert times["CONSOLIDATING"] == times["PACKING"] == times["READY_FOR_DISPATCH"]
