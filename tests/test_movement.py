"""Movement slots (08, invariant 5): movers reserve a limited aisle before they enter it, wait while it is
full, and a cycle of waits (a deadlock) is broken by one of them stepping aside."""
from biohive_contracts import Config, Event
from biohive_sim.scenarios import SCENARIOS
from biohive_sim.sim import Simulation


def clean(sim):
    assert sim.monitor.violations == [], sim.monitor.violations[:3]
    assert sim.bus.errors == []


def live(sim):
    return {(r["node"], r["worker_id"]) for r in sim.db.all(
        "SELECT node, worker_id FROM movement_reservations WHERE released_sim IS NULL AND expires_sim >= ?",
        (sim.clock.now(),))}


def test_a_full_narrow_aisle_makes_movers_wait_and_never_overfills():
    sim = SCENARIOS["random-load"](seed=1, orders=60, config=Config({"narrow_slot_movers": 1}))
    clean(sim)                                                      # invariant 5 checked every tick
    waits = sum(r.stats["slot_waits"] for r in sim.resources.values())
    assert waits > 0 and sum(r.stats["slot_wait_s"] for r in sim.resources.values()) > 0
    assert all(not s for s in sim.world.waiting.values())           # every wait ended
    assert sim.bus.count(Event.MOVEMENT_INTENT) > 0


def test_the_off_switch_reserves_nothing():
    sim = SCENARIOS["random-load"](seed=1, orders=20, config=Config({"movement_reservations": False}))
    clean(sim)
    assert sim.db.scalar("SELECT COUNT(*) FROM movement_reservations") == 0


def test_after_a_database_outage_the_reservations_match_where_movers_stand():
    sim = SCENARIOS["database-down"](seed=1)
    clean(sim)
    sim.run(5)
    for node, wid in live(sim):
        r = sim.resources[wid]
        assert node == r.node or (r.edge_progress > 0 and r.path[:1] == [node]), (wid, node, r.node)


def test_a_deadlock_between_two_aisles_is_broken_by_one_mover_stepping_aside():
    sim = Simulation(seed=1, config=Config({"layout": "loops"}))
    for a in ("A-02", "A-03"):                                      # two one-mover aisles side by side
        sim.db.execute("UPDATE movement_slots SET capacity = 1 WHERE node = ?", (a,))
        sim.world.slot_cap[a] = 1
    w1, w2 = [r for r in sim.resources.values() if r.home_zone.value == "A" and r.rtype.value == "HUMAN"][:2]
    for r, here, there in ((w1, "A-02", "A-03"), (w2, "A-03", "A-02")):
        r.slot_cap = sim.ledger.slot_capacities()
        r.node, r.path, r.phase, r.edge_progress = here, [there], "RETURN", 0.0
        sim.world.enter(r.id, here)
        r.slot_until = {here: sim.ledger.reserve_slot(here, r.id, sim.clock.now())}
        r._slots_dirty = False
    sim.run(60)                                                     # the victim backs out to the hub and comes again
    clean(sim)
    assert w1.stats["deadlocks_resolved"] + w2.stats["deadlocks_resolved"] == 1
    victim = max(w1, w2, key=lambda r: r.id)                        # the same mover is chosen by both
    assert victim.stats["deadlocks_resolved"] == 1
    assert (w1.node, w2.node) == ("A-03", "A-02")                   # both got through
    assert any(e.env.payload["kind"] == "DEADLOCK" for e in sim.bus.events(Event.MOVEMENT_ALERT))
    assert sim.bus.count(Event.DEADLOCK_RESOLVED) == 1
    assert [e.env.payload["reason"] for e in sim.bus.events(Event.ROUTE_UPDATE)] == ["DEADLOCK"]
