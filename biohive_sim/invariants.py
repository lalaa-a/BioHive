"""Runtime invariant monitor (component 21, spec §17.1). A violation fails the run.

  1  a task has exactly one owner zone and at most one live reservation / assigned worker
  2  a worker has at most one live task (a pick batch counts as one), one queued look-ahead task,
     one open bid hold and one active loan
  3  0 <= reserved <= on_hand on every inventory row
  4  a task in a final state never changes  (checked from task_history)
  5  no slot holds more movers than it takes (movement reservations, 08)
  6  no expired signal is acted on          (checked by every agent's inbox; counted, not here)
  7  every READY_FOR_DISPATCH order has every line picked
  8  stock is conserved: sum(on_hand) changes only through RECEIVE / ADJUST / DISPATCH
  +  leased states carry a lease; a worker's active_task_id matches the task's assigned_worker
Invariant 5 (no more movers in a slot than it takes) is checked on the slot reservations (08): every
mover reserves an aisle before entering it. With movement_reservations off it holds trivially.
"""
from __future__ import annotations

from biohive_core.db import Db

CHECKS = {
    "5_slot_within_capacity":
        "SELECT r.node FROM movement_reservations r JOIN movement_slots s ON s.node = r.node "
        "WHERE r.released_sim IS NULL GROUP BY r.node, s.capacity HAVING COUNT(*) > s.capacity",
    "5_one_live_slot_reservation_per_mover_and_slot":
        "SELECT worker_id FROM movement_reservations WHERE released_sim IS NULL GROUP BY worker_id, node HAVING COUNT(*) > 1",
    "1_one_live_reservation_per_task":
        "SELECT task_id FROM task_assignments WHERE released_sim IS NULL GROUP BY task_id HAVING COUNT(*) > 1",
    "1_assigned_worker_matches_reservation":
        "SELECT t.task_id FROM tasks t JOIN task_assignments a ON a.task_id = t.task_id AND a.released_sim IS NULL "
        "WHERE t.assigned_worker IS NULL OR t.assigned_worker <> a.worker_id",
    "1_leased_state_has_worker_and_lease":     # a queued look-ahead task has a worker but no lease yet
        "SELECT task_id FROM tasks WHERE state IN ('RESERVED','ACCEPTED','IN_PROGRESS') "
        "AND (assigned_worker IS NULL OR (lease_expires_sim IS NULL AND NOT (state = 'RESERVED' AND queued_after IS NOT NULL)))",
    "1_queued_task_is_reserved_only":
        "SELECT task_id FROM tasks WHERE queued_after IS NOT NULL AND state <> 'RESERVED'",
    "1_waiting_state_has_no_worker":
        "SELECT task_id FROM tasks WHERE state IN ('AVAILABLE','ADVERTISED','BIDDING') AND assigned_worker IS NOT NULL",
    "2_one_live_task_per_worker":              # several live tasks only as ONE pick batch
        "SELECT worker_id FROM task_assignments WHERE released_sim IS NULL AND queued = 0 GROUP BY worker_id "
        "HAVING COUNT(*) > 1 AND (COUNT(DISTINCT batch_id) <> 1 OR COUNT(batch_id) <> COUNT(*))",
    "2_at_most_one_queued_task_per_worker":
        "SELECT worker_id FROM task_assignments WHERE released_sim IS NULL AND queued = 1 GROUP BY worker_id HAVING COUNT(*) > 1",
    "2_queued_only_behind_live_work":
        "SELECT a.worker_id FROM task_assignments a WHERE a.released_sim IS NULL AND a.queued = 1 AND NOT EXISTS "
        "(SELECT 1 FROM task_assignments b WHERE b.worker_id = a.worker_id AND b.released_sim IS NULL AND b.queued = 0)",
    "2_batch_has_one_worker":
        "SELECT batch_id FROM tasks WHERE batch_id IS NOT NULL AND state IN ('RESERVED','ACCEPTED','IN_PROGRESS','ON_HOLD') "
        "GROUP BY batch_id HAVING COUNT(DISTINCT assigned_worker) > 1",
    "2_worker_active_task_consistent":
        "SELECT s.worker_id FROM worker_status s LEFT JOIN tasks t ON t.task_id = s.active_task_id "
        "WHERE s.active_task_id IS NOT NULL AND (t.task_id IS NULL OR t.assigned_worker IS NULL OR t.assigned_worker <> s.worker_id)",
    "2_one_open_hold_per_worker":
        "SELECT worker_id FROM bid_holds WHERE released = 0 GROUP BY worker_id HAVING COUNT(*) > 1",
    "2_one_active_loan_per_worker":
        "SELECT worker_id FROM worker_loans WHERE status = 'ACTIVE' GROUP BY worker_id HAVING COUNT(*) > 1",
    "3_stock_bounds":
        "SELECT sku || '@' || location_id FROM inventory WHERE on_hand < 0 OR reserved < 0 OR reserved > on_hand",
    "4_final_states_never_change":
        "SELECT task_id FROM task_history WHERE from_state IN ('COMPLETED','CANCELLED','FAILED')",
    "7_ready_orders_fully_picked":
        "SELECT o.order_id FROM orders o JOIN order_items i ON i.order_id = o.order_id "
        "WHERE o.status IN ('READY_FOR_DISPATCH','DISPATCHED') AND i.picked_qty < i.quantity",
}


class InvariantMonitor:
    def __init__(self, db: Db):
        self.db = db
        self.violations: list[tuple[float, str, list]] = []
        self.baseline_stock = self._total_stock()
        self.checks = 0

    def _total_stock(self) -> int:
        return int(self.db.scalar("SELECT COALESCE(SUM(on_hand), 0) FROM inventory") or 0)

    def _stock_delta_from_txns(self) -> int:
        r = self.db.one("SELECT "
                        "COALESCE(SUM(CASE WHEN txn_type IN ('RECEIVE','ADJUST') AND actor <> 'seed' THEN quantity ELSE 0 END), 0) AS plus, "
                        "COALESCE(SUM(CASE WHEN txn_type = 'DISPATCH' THEN quantity ELSE 0 END), 0) AS minus "
                        "FROM inventory_transactions")
        return int(r["plus"]) - int(r["minus"])

    def check(self, now: float) -> list[tuple[str, list]]:
        self.checks += 1
        found = []
        for name, sql in CHECKS.items():
            rows = [list(r.values())[0] for r in self.db.all(sql)]
            if rows:
                found.append((name, rows[:5]))
        expected = self.baseline_stock + self._stock_delta_from_txns()
        actual = self._total_stock()
        if actual != expected:
            found.append(("8_stock_conserved", [f"expected {expected} got {actual}"]))
        for name, rows in found:
            self.violations.append((now, name, rows))
        return found
