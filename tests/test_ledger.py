"""Ledger and database tests: the consistency rules of spec §12.8 and §13 (no agents involved).

Every test runs on SQLite. Set BIOHIVE_PG_URL=postgresql://user@host:port/db to run every test
on PostgreSQL as well (the same schema.sql and Ledger code; the database is wiped per test)."""
import os

import pytest

import seed
from biohive_contracts import Config
from biohive_contracts.enums import FactType
from biohive_contracts.models import Fact
from biohive_core.db import Db
from biohive_core.ledger import Conflict, Ledger, LedgerError, Rejected


PG = os.environ.get("BIOHIVE_PG_URL")


@pytest.fixture(params=["sqlite", pytest.param("postgres", marks=pytest.mark.postgres)])
def L(request, tmp_path):
    if request.param == "sqlite":
        db = seed.build(str(tmp_path / "t.db"))
    else:
        if not PG:
            pytest.skip("set BIOHIVE_PG_URL to run on PostgreSQL")
        db = Db(PG)
        db.reset_postgres()
        db.load_schema()
        seed.seed_db(db)
    yield Ledger(db, Config())
    db.close()


def plan(L, order="ORD-1", lines=(("SKU-101", 2),), now=0.0, **kw):
    ok, why = L.accept_order(order, list(lines), "HIGH", now)
    assert ok, why
    return L.plan_order(order, now, **kw)


def avail(L, sku, loc):
    return L.db.scalar("SELECT on_hand - reserved FROM inventory WHERE sku = ? AND location_id = ?", (sku, loc))


def run_task(L, t, worker, zone, now=1.0):
    """Reserve -> accept -> start, as the zone agent and resource agent would."""
    rsv = L.reserve_task(t["task_id"], worker, zone, L.task(t["task_id"])["version"], now)
    L.accept(t["task_id"], rsv, worker, zone, now)
    L.start(t["task_id"], worker, zone, now)
    return rsv


# ---------------------------------------------------------------- database rules
def test_seed_counts_and_layout(L):
    q = L.db.scalar
    assert q("SELECT COUNT(*) FROM zones") == 4
    assert q("SELECT COUNT(*) FROM locations WHERE type='AISLE'") == 16
    assert q("SELECT COUNT(*) FROM locations WHERE type='RACK'") == 48
    assert q("SELECT COUNT(*) FROM workers") == 16
    assert q("SELECT COUNT(*) FROM workers WHERE resource_type='AMR'") == 4
    assert q("SELECT COUNT(*) FROM locations WHERE type='TOTE'") == 16
    assert q("SELECT capacity FROM locations WHERE location_id='C-04'") == 10


def test_graph_is_connected(L):
    import networkx as nx
    g = nx.Graph()
    g.add_weighted_edges_from((r["from_node"], r["to_node"], r["distance_m"]) for r in L.db.all("SELECT * FROM location_edges"))
    assert nx.is_connected(g)


def test_database_refuses_over_reservation_and_bad_states(L):
    with pytest.raises(L.db.IntegrityError):
        L.db.execute("UPDATE inventory SET reserved = on_hand + 1 WHERE sku='SKU-101'")
    plan(L)
    with pytest.raises(L.db.IntegrityError):
        L.db.execute("UPDATE tasks SET state='DONE'")


def test_database_refuses_second_live_task_for_one_worker(L):
    a, b = plan(L, "ORD-1"), plan(L, "ORD-2")
    L.db.execute("INSERT INTO task_assignments (reservation_id, task_id, worker_id, owner_zone, reserved_sim) VALUES "
                 "('R1', ?, 'W1', 'A', 0)", (a[0]["task_id"],))
    with pytest.raises(L.db.IntegrityError):
        L.db.execute("INSERT INTO task_assignments (reservation_id, task_id, worker_id, owner_zone, reserved_sim) VALUES "
                     "('R2', ?, 'W1', 'A', 0)", (b[0]["task_id"],))


# ---------------------------------------------------------------- orders and the v2 inventory model
def test_two_step_reservation(L):
    assert L.atp("SKU-101") == 80
    ok, _ = L.accept_order("ORD-1", [("SKU-101", 2)], "HIGH", 0)
    assert ok and L.atp("SKU-101") == 78                      # soft (SKU level)
    assert L.db.scalar("SELECT SUM(reserved) FROM inventory WHERE sku='SKU-101'") == 0
    tasks = L.plan_order("ORD-1", 0)
    assert L.atp("SKU-101") == 78                              # now bound to a location instead
    assert L.db.scalar("SELECT SUM(reserved) FROM inventory WHERE sku='SKU-101'") == 2
    assert tasks[0]["state"] == "AVAILABLE" and tasks[0]["location_id"] == "A-01-R01"


def test_order_rejections(L):
    assert L.accept_order("X1", [("SKU-999", 1)], "LOW", 0) == (False, "UNKNOWN_SKU: SKU-999")
    assert L.accept_order("X2", [("SKU-101", 0)], "LOW", 0)[0] is False
    assert L.accept_order("X3", [("SKU-101", 81)], "LOW", 0)[0] is False
    assert L.accept_order("X4", [("SKU-101", 1)], "LOW", 0)[0] is True
    assert L.accept_order("X4", [("SKU-101", 1)], "LOW", 0) == (False, "DUPLICATE_ORDER")   # idempotent create
    assert L.atp("SKU-101") == 79


def test_location_choice_follows_zone_rank(L):
    tasks = plan(L, lines=[("SKU-101", 2)], zone_rank={"A": 0.9, "B": 0.1})
    assert tasks[0]["owner_zone"] == "B"


def test_split_across_locations_when_one_rack_is_short(L):
    tasks = plan(L, lines=[("SKU-101", 60)])
    assert sorted(t["quantity"] for t in tasks) == [10, 50]


def test_available_stock_does_not_rise_after_a_pick(L):
    """Review finding C1: in v1 a pick moved reserved -> picked on the rack row, so available ROSE."""
    t = plan(L)[0]
    before = avail(L, "SKU-101", "A-01-R01")
    run_task(L, t, "W1", "A")
    L.confirm_line(t["task_id"], "W1", 2, 2.0, key="k1")
    assert avail(L, "SKU-101", "A-01-R01") == before          # 48 before and after
    assert L.db.scalar("SELECT on_hand FROM inventory WHERE location_id='TOTE-W1' AND sku='SKU-101'") == 2
    L.complete(t["task_id"], "A", 3.0)
    assert L.db.scalar("SELECT on_hand FROM inventory WHERE location_id='STAGING-01' AND sku='SKU-101'") == 2
    assert L.order_ready("ORD-1")


def test_confirm_line_is_idempotent(L):
    t = plan(L)[0]
    run_task(L, t, "W1", "A")
    assert L.confirm_line(t["task_id"], "W1", 1, 2.0, key="dup") == 1
    assert L.confirm_line(t["task_id"], "W1", 1, 2.0, key="dup") == 1        # replayed: no second move
    assert L.db.scalar("SELECT on_hand FROM inventory WHERE location_id='TOTE-W1'") == 1


# ---------------------------------------------------------------- ownership, holds, leases
def test_only_the_owner_zone_may_reserve(L):
    t = plan(L)[0]
    with pytest.raises(Rejected, match="NOT_OWNER"):
        L.reserve_task(t["task_id"], "W4", "B", t["version"], 1.0)


def test_compare_and_set_rejects_a_stale_version(L):
    t = plan(L)[0]
    L.reserve_task(t["task_id"], "W1", "A", t["version"], 1.0)
    with pytest.raises((Conflict, Rejected)):
        L.reserve_task(t["task_id"], "W2", "A", t["version"], 1.0)


def test_one_worker_cannot_be_reserved_for_two_tasks(L):
    a, b = plan(L, "ORD-1")[0], plan(L, "ORD-2")[0]
    L.reserve_task(a["task_id"], "W1", "A", a["version"], 1.0)
    with pytest.raises(Rejected, match="WORKER_BUSY"):
        L.reserve_task(b["task_id"], "W1", "A", L.task(b["task_id"])["version"], 1.0)


def test_bid_hold_prevents_double_booking_across_zones(L):
    """Review finding C3: a worker can back at most ONE open bid."""
    a, b = plan(L, "ORD-1")[0], plan(L, "ORD-2")[0]
    assert L.place_hold("W4", a["task_id"], "B", until=5.0, now=1.0)
    assert L.place_hold("W4", b["task_id"], "B", until=5.0, now=1.0) is None
    with pytest.raises(Rejected, match="WORKER_HELD"):
        L.reserve_task(b["task_id"], "W4", "A", L.task(b["task_id"])["version"], 2.0)
    L.reserve_task(a["task_id"], "W4", "A", L.task(a["task_id"])["version"], 2.0)   # the held task is fine
    assert L.db.scalar("SELECT COUNT(*) FROM bid_holds WHERE released = 0") == 0     # hold consumed
    assert L.place_hold("W5", b["task_id"], "B", until=3.0, now=2.0)
    assert L.expire_holds(3.5) == 1


def test_reserved_lease_expires_and_counts_a_reassignment(L):
    t = plan(L)[0]
    L.reserve_task(t["task_id"], "W1", "A", t["version"], 1.0)
    assert L.expire_leases(5.0) == []
    expired = L.expire_leases(12.0)
    assert expired[0]["state"] == "AVAILABLE" and expired[0]["reassign_count"] == 1
    assert L.worker("W1")["active_task_id"] is None


def test_active_lease_is_renewed_by_the_assignee_only(L):
    t = plan(L)[0]
    run_task(L, t, "W1", "A", now=1.0)
    assert L.renew_lease(t["task_id"], "W1", 25.0) == 55.0
    with pytest.raises(Rejected):
        L.renew_lease(t["task_id"], "W2", 25.0)
    assert L.expire_leases(40.0) == []                        # renewed: still owned
    assert L.expire_leases(60.0)[0]["state"] == "AVAILABLE"


def test_lost_worker_mid_pick_keeps_only_the_remainder_and_recovers_the_tote(L):
    t = plan(L, lines=[("SKU-101", 3)])[0]
    run_task(L, t, "W1", "A")
    L.confirm_line(t["task_id"], "W1", 1, 2.0, key="k")
    L.expire_leases(100.0)
    back = L.task(t["task_id"])
    assert back["state"] == "AVAILABLE" and back["quantity"] == 2 and back["remaining_qty"] == 2
    rec = L.db.one("SELECT * FROM tasks WHERE task_type = 'TOTE_RECOVERY'")
    assert rec["source_location"] == "TOTE-W1" and rec["quantity"] == 1 and rec["order_id"] == "ORD-1"


def test_decline_does_not_count_but_expiries_do_and_the_limit_fails_the_task(L):
    t = plan(L)[0]
    rsv = L.reserve_task(t["task_id"], "W1", "A", t["version"], 0.0)
    L.decline(t["task_id"], rsv, "W1", "A", 1.0)
    assert L.task(t["task_id"])["reassign_count"] == 0
    now = 2.0
    for i in range(4):
        L.reserve_task(t["task_id"], f"W{i + 1}", "A", L.task(t["task_id"])["version"], now)
        now += 11.0
        L.expire_leases(now)
    assert L.task(t["task_id"])["state"] == "FAILED"
    assert avail(L, "SKU-101", "A-01-R01") == 50               # bound stock released
    assert L.db.scalar("SELECT status FROM orders WHERE order_id='ORD-1'") == "FAILED"


def test_contract_net_path(L):
    t = plan(L)[0]
    L.advertise(t["task_id"], "A", 1.0)
    L.first_bid(t["task_id"], "A", 1.5)
    L.place_hold("W4", t["task_id"], "B", 5.0, 1.5)
    L.record_bid("BID-1", t["task_id"], "B", "W4", {"t_travel": 40}, 60.0, 1.5)
    rsv = L.reserve_task(t["task_id"], "W4", "A", L.task(t["task_id"])["version"], 3.0, bid_id="BID-1")
    L.accept(t["task_id"], rsv, "W4", "A", 4.0)
    loan = L.db.one("SELECT * FROM worker_loans WHERE status='ACTIVE'")
    assert loan["worker_id"] == "W4" and loan["from_zone"] == "B" and loan["to_zone"] == "A"
    L.start(t["task_id"], "W4", "A", 5.0)
    L.confirm_line(t["task_id"], "W4", 2, 6.0, key="x")
    L.complete(t["task_id"], "A", 7.0)
    assert L.db.scalar("SELECT status FROM worker_loans WHERE loan_id = ?", (loan["loan_id"],)) == "ENDED"


def test_no_bids_increments_hops(L):
    t = plan(L)[0]
    L.advertise(t["task_id"], "A", 1.0)
    assert L.no_bids(t["task_id"], "A", 3.0)["hops"] == 1


# ---------------------------------------------------------------- exceptions (spec §11)
def test_short_pick_adjusts_rebinds_and_creates_a_cycle_count(L):
    t = plan(L, lines=[("SKU-310", 3)])[0]
    assert t["location_id"] == "D-01-R02"
    run_task(L, t, "W10", "D")
    L.confirm_line(t["task_id"], "W10", 1, 2.0, key="a")
    new = L.report_short(t["task_id"], "W10", 2, 2.0, key="b")
    assert L.db.scalar("SELECT on_hand FROM inventory WHERE sku='SKU-310' AND location_id='D-01-R02'") == 72
    nt = L.task(new)
    assert nt["location_id"] == "C-03-R02" and nt["quantity"] == 2 and nt["order_id"] == "ORD-1"
    assert L.db.scalar("SELECT COUNT(*) FROM tasks WHERE task_type='CYCLE_COUNT'") == 1
    assert L.task(t["task_id"])["remaining_qty"] == 0


def test_cancel_after_partial_pick_returns_stock(L):
    tasks = plan(L, lines=[("SKU-101", 2), ("SKU-205", 1)])
    a = next(t for t in tasks if t["sku"] == "SKU-101")
    run_task(L, a, "W1", "A")
    L.confirm_line(a["task_id"], "W1", 2, 2.0, key="k")
    L.complete(a["task_id"], "A", 3.0)
    returns = L.cancel_order("ORD-1", 4.0)
    assert len(returns) == 1
    rt = L.task(returns[0])
    assert rt["task_type"] == "RETURN_TO_STOCK" and rt["source_location"] == "STAGING-01" and rt["quantity"] == 2
    assert L.db.scalar("SELECT SUM(reserved) FROM inventory") == 0
    assert L.db.scalar("SELECT status FROM orders WHERE order_id='ORD-1'") == "CANCELLED"
    run_task(L, rt, "W1", "A", now=5.0)
    L.confirm_line(rt["task_id"], "W1", 2, 6.0, key="r")
    L.complete(rt["task_id"], "A", 7.0)
    assert L.db.scalar("SELECT on_hand FROM inventory WHERE sku='SKU-101' AND location_id='A-01-R01'") == 50


def test_safety_hold_pauses_the_lease(L):
    t = plan(L)[0]
    run_task(L, t, "W1", "A", now=0.0)
    L.hold_for_safety(t["task_id"], 10.0)
    assert L.expire_leases(100.0) == []                       # paused, not expired
    back = L.resume_after_safety(t["task_id"], 100.0)
    assert back["state"] == "IN_PROGRESS" and back["lease_expires_sim"] == 120.0


def test_custody_moves_only_waiting_tasks_and_returns_them(L):
    tasks = plan(L, lines=[("SKU-205", 1), ("SKU-310", 1)], zone_rank={"D": 1})
    waiting, busy = tasks
    run_task(L, busy, "W7", "C")
    moved = L.take_custody("C", "A", 40.0)
    assert moved == [waiting["task_id"]]
    assert L.task(busy["task_id"])["owner_zone"] == "C"
    assert L.return_custody("C", "A", moved, 80.0) == moved


def test_ledger_down_queues_facts_and_replays_once(L):
    t = plan(L)[0]
    run_task(L, t, "W1", "A")
    L.available = False
    with pytest.raises(LedgerError):
        L.confirm_line(t["task_id"], "W1", 2, 2.0, key="f1")
    L.available = True
    assert L.grant_outage_grace(50.0) == 1
    f = Fact(fact_type=FactType.LINE_PICKED, task_id=t["task_id"], worker_id="W1", quantity=2, sim_time=2.0, idempotency_key="f1")
    assert L.report_fact(f) == {"applied": True, "remaining": 0}
    assert L.report_fact(f)["remaining"] == 0                 # replayed twice: applied once
    assert L.db.scalar("SELECT on_hand FROM inventory WHERE location_id='TOTE-W1'") == 2


def test_dispatch_removes_stock_from_staging(L):
    t = plan(L)[0]
    run_task(L, t, "W1", "A")
    L.confirm_line(t["task_id"], "W1", 2, 2.0, key="k")
    L.complete(t["task_id"], "A", 3.0)
    assert L.mark_ready("ORD-1", 3.0)
    L.dispatch_order("ORD-1", 4.0)
    assert L.db.scalar("SELECT on_hand FROM inventory WHERE location_id='STAGING-01'") == 0


def test_commands_only_accept_their_own_source_states(L):
    """Found by the property test: no_bids() on an ACCEPTED task used the legal ACCEPTED -> AVAILABLE
    arrow and orphaned the worker. Each command now checks its own source states."""
    t = plan(L)[0]
    rsv = L.reserve_task(t["task_id"], "W1", "A", t["version"], 1.0)
    L.accept(t["task_id"], rsv, "W1", "A", 1.0)
    for bad in (lambda: L.no_bids(t["task_id"], "A", 2.0), lambda: L.accept(t["task_id"], rsv, "W1", "A", 2.0),
                lambda: L.complete(t["task_id"], "A", 2.0), lambda: L.resume_after_safety(t["task_id"], 2.0)):
        with pytest.raises(Rejected, match="WRONG_STATE"):
            bad()
    assert L.task(t["task_id"])["state"] == "ACCEPTED"


# ---------------------------------------------------------------- Member 1 handshakes (M1 guide §10.1)
def test_reserve_next_holds_one_live_plus_one_queued_and_the_lease_starts_on_activation(L):
    a, b, c = (plan(L, f"ORD-{i}")[0] for i in (1, 2, 3))
    run_task(L, a, "W1", "A")
    with pytest.raises(Rejected, match="WORKER_BUSY"):                       # never two live tasks
        L.reserve_task(b["task_id"], "W1", "A", L.task(b["task_id"])["version"], 2.0)
    L.reserve_next(b["task_id"], "W1", "A", L.task(b["task_id"])["version"], 2.0)
    q = L.task(b["task_id"])
    assert q["state"] == "RESERVED" and q["lease_expires_sim"] is None and q["queued_after"] == a["task_id"]
    with pytest.raises(Rejected, match="QUEUE_FULL"):                        # at most one queued task
        L.reserve_next(c["task_id"], "W1", "A", L.task(c["task_id"])["version"], 2.0)
    L.confirm_line(a["task_id"], "W1", a["quantity"], 3.0)
    L.complete(a["task_id"], "A", 3.0)
    q, w = L.task(b["task_id"]), L.worker("W1")
    assert q["lease_expires_sim"] == pytest.approx(3.0 + L.cfg["lease_reserved_s"])   # lease starts now
    assert w["active_task_id"] == b["task_id"] and w["queued_task_id"] is None


def test_reserve_batch_is_all_or_nothing_and_records_the_route(L):
    a, b = plan(L, "ORD-1")[0], plan(L, "ORD-2")[0]
    with pytest.raises(Conflict):                                             # one stale version ...
        L.reserve_batch([a["task_id"], b["task_id"]], "W1", "A", [a["version"], b["version"] + 1], 1.0)
    assert L.task(a["task_id"])["state"] == "AVAILABLE"                       # ... reserves nothing
    assert L.worker("W1")["active_task_id"] is None and L.db.scalar("SELECT COUNT(*) FROM batches") == 0
    bid, rsvs = L.reserve_batch([b["task_id"], a["task_id"]], "W1", "A", [b["version"], a["version"]], 1.0,
                                sequence=[b["task_id"], a["task_id"]], route_time_s=12.5)
    tasks = [L.task(t) for t in (a["task_id"], b["task_id"])]
    assert len(rsvs) == 2 and {t["assigned_worker"] for t in tasks} == {"W1"} and {t["batch_id"] for t in tasks} == {bid}
    row = L.db.one("SELECT * FROM batches WHERE batch_id = ?", (bid,))
    assert row["route_time_s"] == 12.5 and b["task_id"] in row["sequence"]


def test_preempt_only_before_the_task_starts_and_does_not_count_a_reassignment(L):
    a, b = plan(L, "ORD-1")[0], plan(L, "ORD-2")[0]
    L.reserve_task(a["task_id"], "W1", "A", a["version"], 1.0)
    L.preempt(a["task_id"], "A", 2.0)
    t = L.task(a["task_id"])
    assert t["state"] == "AVAILABLE" and t["reassign_count"] == 0 and L.worker("W1")["active_task_id"] is None
    run_task(L, b, "W1", "A", now=3.0)                                       # IN_PROGRESS
    with pytest.raises(Rejected):
        L.preempt(b["task_id"], "A", 4.0)


def test_one_active_loan_per_worker_and_end_loan_returns_an_idle_worker_home(L):
    loan = L.start_loan("W1", "A", "B", 1.0)
    assert L.worker("W1")["zone_id"] == "B"
    with pytest.raises(Rejected, match="ON_LOAN"):
        L.start_loan("W1", "A", "C", 2.0)
    L.end_loan(loan, 3.0)
    assert L.worker("W1")["zone_id"] == "A" and not L.active_loans()
    with pytest.raises(Rejected, match="NO_ACTIVE_LOAN"):
        L.end_loan(loan, 4.0)


def test_zone_stock_is_a_read_only_view_of_the_zones_racks(L):
    rows = L.zone_stock("C")
    assert rows and {r["location_id"][:2] for r in rows} == {"C-"}
    assert {"sku", "location_id", "on_hand", "reserved", "reorder_min"} <= set(rows[0])
    before = L.db.scalar("SELECT SUM(on_hand) FROM inventory")
    L.zone_stock("C")
    assert L.db.scalar("SELECT SUM(on_hand) FROM inventory") == before


# ---------------------------------------------------------------- review findings: keys and leases
def test_an_idempotency_key_is_bound_to_its_command_task_and_worker(L):
    """A key reused on another task used to return the first task's result and change nothing."""
    a = plan(L)[0]
    b = plan(L, order="ORD-2", lines=[("SKU-310", 3)])[0]
    run_task(L, a, "W1", "A")
    run_task(L, b, "W10", "D")
    assert L.confirm_line(a["task_id"], "W1", 1, 2.0, key="k") == 1
    assert L.confirm_line(a["task_id"], "W1", 1, 2.0, key="k") == 1           # a true replay still answers
    with pytest.raises(Rejected, match="KEY_REUSED"):
        L.confirm_line(b["task_id"], "W10", 1, 2.0, key="k")                 # another task and worker
    with pytest.raises(Rejected, match="KEY_REUSED"):
        L.report_short(a["task_id"], "W1", 1, 2.0, key="k")                  # another command
    assert L.task(b["task_id"])["remaining_qty"] == 3                        # nothing applied
    assert L.confirm_line(b["task_id"], "W10", 1, 2.0, key="k2") == 2


def test_a_lease_that_ran_out_is_not_revived(L):
    """A lease that ended at 31 s could be renewed at 131 s, before expiry had processed it."""
    t = plan(L)[0]
    run_task(L, t, "W1", "A", now=1.0)
    end = L.task(t["task_id"])["lease_expires_sim"]
    assert L.renew_lease(t["task_id"], "W1", end) == end + L.cfg["lease_active_s"]   # at the deadline: on time
    end = L.task(t["task_id"])["lease_expires_sim"]
    with pytest.raises(Rejected, match="CANNOT_RENEW"):
        L.renew_lease(t["task_id"], "W1", end + 100.0)
    assert L.task(t["task_id"])["lease_expires_sim"] == end                 # unchanged
    assert L.expire_leases(end + 100.0)[0]["state"] == "AVAILABLE"


def test_a_database_from_before_key_binding_gains_the_columns():
    """CREATE TABLE IF NOT EXISTS leaves an old ledger_commands as it was; load_schema adds the new columns,
    and an old row (bound to its command only) still replays."""
    from biohive_core.db import Db
    db = Db("sqlite://:memory:")
    db.execute("CREATE TABLE ledger_commands (idempotency_key TEXT PRIMARY KEY, command TEXT NOT NULL, "
               "result TEXT, sim_time DOUBLE PRECISION NOT NULL)")
    db.execute("INSERT INTO ledger_commands VALUES ('old', 'confirm_line', '{\"remaining\": 4}', 1.0)")
    db.load_schema()
    assert {"task_id", "worker_id"} <= db.columns("ledger_commands")
    db.load_schema()                                                # running it again changes nothing
    row = db.one("SELECT * FROM ledger_commands WHERE idempotency_key = 'old'")
    assert row["task_id"] is None and row["command"] == "confirm_line"


# ---------------------------------------------------------------- movement slots (08, invariant 5)
def test_a_slot_takes_its_capacity_then_records_a_wait(L):
    hold = L.cfg["slot_hold_s"]
    assert L.slot_capacities()["A-04"] == L.cfg["narrow_slot_movers"] == 2
    assert L.reserve_slot("A-04", "W1", 0.0) == hold
    assert L.reserve_slot("A-04", "W2", 0.0) == hold
    assert L.reserve_slot("A-04", "W3", 1.0) is None                        # full
    assert L.db.one("SELECT node, since_sim FROM movement_waits WHERE worker_id = 'W3'") == {"node": "A-04", "since_sim": 1.0}
    assert L.reserve_slot("A-04", "W3", 2.0) is None
    assert L.db.scalar("SELECT since_sim FROM movement_waits WHERE worker_id = 'W3'") == 1.0   # same wait
    assert L.reserve_slot("A-04", "W1", 3.0) == 3.0 + hold                  # a holder renews, never waits
    assert L.release_slots("W1", 4.0) == 1
    assert L.reserve_slot("A-04", "W3", 4.0) == 4.0 + hold
    assert L.db.scalar("SELECT COUNT(*) FROM movement_waits") == 0
    assert L.reserve_slot("A-HUB", "W4", 4.0) == 4.0 + hold                 # not a slot: nothing written
    assert L.db.scalar("SELECT COUNT(*) FROM movement_reservations WHERE node = 'A-HUB'") == 0


def test_an_unrenewed_slot_lapses_and_force_records_a_mover_already_inside(L):
    hold = L.cfg["slot_hold_s"]
    L.reserve_slot("A-04", "W1", 0.0)
    L.reserve_slot("A-04", "W2", 0.0)
    assert L.reserve_slot("A-04", "W3", 0.0, force=True) == hold             # stood there through an outage
    assert L.expire_slots(hold + 1) == 3
    assert L.db.scalar("SELECT COUNT(*) FROM movement_reservations WHERE released_sim IS NULL") == 0
    assert L.reserve_slot("A-04", "W4", hold + 1) is not None


def test_release_keeps_the_slots_named(L):
    for n in ("A-02", "A-03", "A-04"):
        L.reserve_slot(n, "W1", 0.0)
    assert L.release_slots("W1", 1.0, keep=["A-03", "A-04"]) == 1
    assert {r["node"] for r in L.db.all("SELECT node FROM movement_reservations WHERE released_sim IS NULL")} == {"A-03", "A-04"}


def test_a_cycle_of_waits_is_found_from_every_mover_in_it(L):
    for w in ("W1", "W2"):
        L.reserve_slot("A-04", w, 0.0)
    for w in ("W3", "W4"):
        L.reserve_slot("B-04", w, 0.0)
    assert L.reserve_slot("B-04", "W1", 1.0) is None                        # W1 (in A-04) waits for B-04
    assert L.wait_cycle("W1", 1.0) == []                                     # nobody in B-04 waits: no cycle
    assert L.reserve_slot("A-04", "W3", 1.0) is None                        # W3 (in B-04) waits for A-04
    assert L.wait_cycle("W1", 1.0) == ["W1", "W3"]
    assert L.wait_cycle("W3", 1.0) == ["W3", "W1"]
    assert L.wait_cycle("W2", 1.0) == []                                     # W2 holds, but does not wait
    L.release_slots("W1", 2.0)                                               # W1 steps aside
    assert L.wait_cycle("W3", 2.0) == []
    assert L.reserve_slot("A-04", "W3", 2.0) is not None


def test_a_lapsed_reservation_is_closed_before_a_new_one_and_a_wait_can_be_cleared(L):
    hold = L.cfg["slot_hold_s"]
    L.reserve_slot("A-04", "W1", 0.0)
    assert L.reserve_slot("A-04", "W1", hold + 5, force=True) == 2 * hold + 5   # expire_slots never ran
    assert L.db.scalar("SELECT COUNT(*) FROM movement_reservations WHERE released_sim IS NULL") == 1
    L.reserve_slot("A-04", "W2", hold + 5)
    assert L.reserve_slot("A-04", "W3", hold + 5) is None
    L.clear_wait("W3")
    assert L.wait_cycle("W3", hold + 5) == [] and L.db.scalar("SELECT COUNT(*) FROM movement_waits") == 0
