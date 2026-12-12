"""Ledger API (spec v2.0 §12.8, components 02 + 10): the ONLY way agents change shared state.

The Ledger enforces consistency rules. It makes no allocation, routing or cooperation
decision: those stay in the agents. Every command
  * runs in one database transaction (all or nothing)
  * uses compare-and-set on version columns; a lost race raises Conflict
  * raises Rejected when a rule is broken (not owner, worker busy, illegal transition ...)
  * is idempotent when given an idempotency key

    ledger = Ledger(db, Config(), publish=callback)
    ok, reason = ledger.accept_order("ORD-1", [("SKU-101", 2)], "HIGH", now=0)
    tasks = ledger.plan_order("ORD-1", now=0)
    rsv = ledger.reserve_task("TASK-501", "W1", caller_zone="A", expected_version=2, now=1)

`publish(event, payload_model, correlation_id)` is called after each successful command so the
caller can put TASK_STATUS / TASK_RESERVED / LEASE_EXPIRED ... on the bus.
"""
from __future__ import annotations

import itertools
import json
import re
from typing import Callable, Iterable, Mapping, Optional

from biohive_contracts import Config
from biohive_contracts.enums import (
    Event, InventoryTxnType as Tx, Priority, TaskState as S, TaskType, WorkerStatus, ZoneId,
)
from biohive_contracts.models import (
    InventoryEvent, LeaseEvent, ReturnToStockCreated, ShortPick, TaskReserved, TaskStatus, WorkerLoan,
)
from biohive_contracts.topics import safety_key
from biohive_contracts.state_machine import (
    LEASED_STATES, WAITING_STATES, IllegalTransition, assert_transition, is_final,
)

from .db import Db

DEFAULT_DUE_S = {"URGENT": 180.0, "HIGH": 300.0, "NORMAL": 600.0, "LOW": 1200.0}
BLOCKED = {WorkerStatus.PAUSED.value, WorkerStatus.BREAK.value, WorkerStatus.OFFLINE.value,
           WorkerStatus.UNAVAILABLE.value}
STAGING = "STAGING-01"
STORAGE_TYPES = ("RACK", "SHELF")

Publish = Callable[[Event, object, Optional[str]], None]


class LedgerError(Exception):
    pass


class Conflict(LedgerError):
    """Compare-and-set lost: someone changed the row after you read it. Re-read and decide again."""


class Rejected(LedgerError):
    """A consistency rule refused the command."""


class Ledger:
    def __init__(self, db: Db, cfg: Optional[Config] = None, publish: Optional[Publish] = None,
                 actor: str = "ledger"):
        self.db, self.cfg, self.actor = db, cfg or Config(), actor
        self.publish: Publish = publish or (lambda *a, **k: None)
        self._counters: dict[str, itertools.count] = {}
        self.available = True          # simulator can take the ledger "down" (DATABASE_DOWN)
        self._pending: list = []

    # ================================================================ helpers
    def _next(self, prefix: str, table: str, col: str, width: int = 5) -> str:
        """Deterministic ids: PREFIX-<n>, continuing after the largest id already in the table.
        (PostgreSQL deployments with several ledger processes should switch to sequences.)"""
        if prefix not in self._counters:
            nums = []
            for r in self.db.all(f"SELECT {col} AS v FROM {table}"):
                m = re.match(rf"{prefix}-(\d+)$", r["v"] or "")
                if m:
                    nums.append(int(m.group(1)))
            self._counters[prefix] = itertools.count(max(nums, default=500 if prefix == "TASK" else 0) + 1)
        n = next(self._counters[prefix])
        return f"TASK-{n}" if prefix == "TASK" else f"{prefix}-{n:0{width}d}"

    def _check_up(self) -> None:
        if not self.available:
            raise LedgerError("LEDGER_UNAVAILABLE")

    def _txn(self, tx: Tx, sku: str, qty: int, now: float, location: Optional[str] = None,
             to_location: Optional[str] = None, order_id: Optional[str] = None,
             task_id: Optional[str] = None, key: Optional[str] = None, publish_as: Optional[Event] = None) -> str:
        txn_id = self._next("TXN", "inventory_transactions", "txn_id", 6)
        self.db.execute("INSERT INTO inventory_transactions (txn_id, txn_type, sku, location_id, to_location, quantity, "
                        "order_id, task_id, actor, sim_time, idempotency_key) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                        (txn_id, tx.value, sku, location, to_location, qty, order_id, task_id, self.actor, now, key))
        if publish_as:
            self._pending.append((publish_as, InventoryEvent(txn_id=txn_id, txn_type=tx, sku=sku, location_id=location,
                                                             to_location=to_location, quantity=qty, order_id=order_id,
                                                             task_id=task_id), order_id))
        return txn_id

    def _move(self, sku: str, src: str, dst: str, qty: int, release_reserved_at_src: bool) -> None:
        """Move on_hand from src to dst. If release_reserved_at_src, the moved units were reserved at src."""
        res = qty if release_reserved_at_src else 0
        n = self.db.rowcount("UPDATE inventory SET on_hand = on_hand - ?, reserved = reserved - ?, version = version + 1 "
                             "WHERE sku = ? AND location_id = ? AND on_hand >= ? AND reserved >= ?",
                             (qty, res, sku, src, qty, res))
        if n != 1:
            raise Rejected(f"STOCK_MOVE_FAILED {sku} {src}->{dst} x{qty}")
        self._add_on_hand(sku, dst, qty)

    def _add_on_hand(self, sku: str, loc: str, qty: int) -> None:
        if self.db.rowcount("UPDATE inventory SET on_hand = on_hand + ?, version = version + 1 WHERE sku = ? AND location_id = ?",
                            (qty, sku, loc)) == 0:
            self.db.execute("INSERT INTO inventory (sku, location_id, on_hand, reserved, version, updated_sim) VALUES (?,?,?,0,1,0)",
                            (sku, loc, qty))

    def _history(self, task_id: str, src: Optional[str], dst: str, actor: str, reason: Optional[str], now: float,
                 causation: Optional[str] = None) -> None:
        self.db.execute("INSERT INTO task_history VALUES (?,?,?,?,?,?,?)", (task_id, src, dst, actor, reason, causation, now))

    def _flush(self) -> None:
        pending, self._pending = self._pending, []
        for ev, payload, corr in pending:
            self.publish(ev, payload, corr)

    def _begin(self) -> None:
        self._check_up()
        self._pending: list = []

    def task(self, task_id: str) -> Optional[dict]:
        return self.db.one("SELECT * FROM tasks WHERE task_id = ?", (task_id,))

    def owned_tasks(self, zone: str) -> list[dict]:
        """Read model for a Zone Agent: its non-final tasks (the database is the authority)."""
        self._check_up()
        return self.db.all("SELECT * FROM tasks WHERE owner_zone = ? AND state NOT IN ('COMPLETED','CANCELLED','FAILED') "
                           "ORDER BY task_id", (str(zone),))

    def open_tasks(self) -> list[dict]:
        self._check_up()
        return self.db.all("SELECT * FROM tasks WHERE state NOT IN ('COMPLETED','CANCELLED','FAILED') ORDER BY task_id")

    def _task_or_raise(self, task_id: str) -> dict:
        t = self.task(task_id)
        if t is None:
            raise Rejected(f"UNKNOWN_TASK {task_id}")
        return t

    def _set_state(self, t: dict, dst: S, actor: str, now: float, reason: Optional[str] = None,
                   extra: Optional[Mapping] = None, reassign: bool = False, causation: Optional[str] = None) -> dict:
        """CAS a task to dst. extra = other columns to set. Returns the updated row."""
        src = S(t["state"])
        try:
            assert_transition(src, dst)
        except IllegalTransition as exc:
            raise Rejected(str(exc)) from exc
        cols = {"state": dst.value, "updated_sim": now, **(extra or {})}
        sets = ", ".join(f"{k} = ?" for k in cols) + ", version = version + 1"
        if reassign:
            sets += ", reassign_count = reassign_count + 1"
        n = self.db.rowcount(f"UPDATE tasks SET {sets} WHERE task_id = ? AND version = ? AND state = ?",
                             (*cols.values(), t["task_id"], t["version"], src.value))
        if n != 1:
            raise Conflict(f"{t['task_id']} changed (expected v{t['version']} {src})")
        self._history(t["task_id"], src.value, dst.value, actor, reason, now, causation)
        new = self.task(t["task_id"])
        self._pending.append((Event.TASK_STATUS, TaskStatus(
            task_id=new["task_id"], state=dst, previous=src, owner_zone=ZoneId(new["owner_zone"]),
            worker_id=new["assigned_worker"], reason=reason), new["order_id"] or new["task_id"]))
        return new

    @staticmethod
    def _require(t: dict, *states: S) -> None:
        """Each command accepts only its own source states. The state machine alone is not enough:
        e.g. ACCEPTED -> AVAILABLE is legal for a lost worker but must never happen through no_bids()."""
        if S(t["state"]) not in states:
            raise Rejected(f"WRONG_STATE {t['task_id']} is {t['state']}, command needs {'/'.join(s.value for s in states)}")

    def _owner(self, t: dict, caller_zone: Optional[str]) -> None:
        if caller_zone is not None and t["owner_zone"] != str(caller_zone):
            raise Rejected(f"NOT_OWNER {caller_zone} is not owner of {t['task_id']} ({t['owner_zone']})")

    def _idempotent(self, key: Optional[str], command: str, now: float, task_id: str, worker_id: str) -> Optional[dict]:
        """Return the stored result if this key was applied already, else record it. A key is bound to the
        command, task and worker it was first used for: reusing it for anything else is refused, not
        answered with another command's result."""
        if key is None:
            return None
        row = self.db.one("SELECT command, task_id, worker_id, result FROM ledger_commands WHERE idempotency_key = ?", (key,))
        if row is not None:
            bound = (row["command"], row["task_id"], row["worker_id"]) if row["task_id"] is not None else (row["command"],)
            if bound != (command, task_id, worker_id)[:len(bound)]:    # rows from before D27 bind the command only
                raise Rejected(f"KEY_REUSED {key} belongs to {row['command']} {row['task_id']} by {row['worker_id']}")
            return json.loads(row["result"] or "{}") | {"duplicate": True}
        self.db.execute("INSERT INTO ledger_commands (idempotency_key, command, result, sim_time, task_id, worker_id) "
                        "VALUES (?,?,?,?,?,?)", (key, command, None, now, task_id, worker_id))
        return None

    def _store_result(self, key: Optional[str], result: dict) -> None:
        if key is not None:
            self.db.execute("UPDATE ledger_commands SET result = ? WHERE idempotency_key = ?", (json.dumps(result), key))

    # ================================================================ orders and inventory (02, 03)
    def atp(self, sku: str) -> int:
        return int(self.db.scalar("SELECT atp FROM v_atp WHERE sku = ?", (sku,)) or 0)

    def accept_order(self, order_id: str, lines: Iterable[tuple[str, int]], priority: str | Priority = "NORMAL",
                     now: float = 0.0, due_sim: Optional[float] = None) -> tuple[bool, str]:
        """Validate and SOFT-reserve stock at SKU level (two-step reservation, step 1)."""
        self._begin()
        priority = Priority(priority).value
        merged: dict[str, int] = {}
        for sku, qty in lines:
            if qty <= 0:
                return self._reject_order(order_id, priority, now, f"INVALID_QUANTITY: {sku} x{qty}")
            merged[sku] = merged.get(sku, 0) + int(qty)
        if self.db.one("SELECT 1 AS x FROM orders WHERE order_id = ?", (order_id,)):
            return False, "DUPLICATE_ORDER"
        due = due_sim if due_sim is not None else now + DEFAULT_DUE_S[priority]
        try:
            with self.db.tx():
                for sku in merged:
                    if not self.db.one("SELECT 1 AS x FROM products WHERE sku = ?", (sku,)):
                        raise Rejected(f"UNKNOWN_SKU: {sku}")
                self.db.execute("INSERT INTO orders (order_id, priority, status, arrival_sim, due_sim) VALUES (?,?,?,?,?)",
                                (order_id, priority, "RESERVED", now, due))
                for line, (sku, qty) in enumerate(merged.items(), start=1):
                    if self.atp(sku) < qty:
                        raise Rejected(f"INSUFFICIENT_STOCK: {sku} x{qty} (atp {self.atp(sku)})")
                    self.db.execute("INSERT INTO sku_reservations VALUES (?,?,?,?)", (order_id, sku, qty, "SOFT"))
                    self.db.execute("INSERT INTO order_items VALUES (?,?,?,?,?)", (order_id, line, sku, qty, 0))
                    self._txn(Tx.SOFT_RESERVE, sku, qty, now, order_id=order_id, publish_as=Event.INVENTORY_RESERVED)
                self.db.execute("INSERT INTO order_status_history VALUES (?,?,?,?)", (order_id, "RESERVED", now, None))
        except Rejected as exc:
            self._pending = []
            return self._reject_order(order_id, priority, now, str(exc))
        self._flush()
        return True, "RESERVED"

    def _reject_order(self, order_id: str, priority: str, now: float, reason: str) -> tuple[bool, str]:
        if not self.db.one("SELECT 1 AS x FROM orders WHERE order_id = ?", (order_id,)):
            with self.db.tx():
                self.db.execute("INSERT INTO orders (order_id, priority, status, arrival_sim, reason) VALUES (?,?,?,?,?)",
                                (order_id, priority, "REJECTED", now, reason))
                self.db.execute("INSERT INTO order_status_history VALUES (?,?,?,?)", (order_id, "REJECTED", now, reason))
        return False, reason

    def plan_order(self, order_id: str, now: float, zone_rank: Optional[Mapping[str, float]] = None,
                   zone_preference: Optional[list[str]] = None) -> list[dict]:
        """Bind soft reservations to locations and create one PICKING task per location chunk
        (two-step reservation, step 2). zone_rank: lower = preferred (e.g. forecast load)."""
        self._begin()
        order = self.db.one("SELECT * FROM orders WHERE order_id = ?", (order_id,))
        if order is None or order["status"] != "RESERVED":
            raise Rejected(f"ORDER_NOT_PLANNABLE {order_id} ({order and order['status']})")
        pref = {z: i for i, z in enumerate(zone_preference or [])}
        rank = lambda z: (pref.get(z, 99), (zone_rank or {}).get(z, 0.0))
        created: list[dict] = []
        with self.db.tx():
            for soft in self.db.all("SELECT * FROM sku_reservations WHERE order_id = ? AND status = 'SOFT'", (order_id,)):
                need = soft["qty_soft"]
                cands = self.db.all(
                    "SELECT i.location_id, i.on_hand - i.reserved AS avail, i.version, l.zone_id, l.graph_node "
                    "FROM inventory i JOIN locations l ON l.location_id = i.location_id "
                    "WHERE i.sku = ? AND l.type IN ('RACK','SHELF') AND i.on_hand - i.reserved > 0", (soft["sku"],))
                cands.sort(key=lambda c: (rank(c["zone_id"]), -c["avail"], c["location_id"]))
                for c in cands:
                    if need == 0:
                        break
                    q = min(need, c["avail"])
                    if self.db.rowcount("UPDATE inventory SET reserved = reserved + ?, version = version + 1 "
                                        "WHERE sku = ? AND location_id = ? AND version = ?",
                                        (q, soft["sku"], c["location_id"], c["version"])) != 1:
                        raise Conflict(f"inventory {soft['sku']}@{c['location_id']} changed")
                    task = self._create_task(order_id=order_id, task_type=TaskType.PICKING, owner_zone=c["zone_id"],
                                             location_id=c["location_id"], graph_node=c["graph_node"], sku=soft["sku"],
                                             qty=q, priority=order["priority"], deadline=order["due_sim"], now=now)
                    self._txn(Tx.BIND, soft["sku"], q, now, location=c["location_id"], order_id=order_id,
                              task_id=task["task_id"], publish_as=Event.INVENTORY_BOUND)
                    created.append(task)
                    need -= q
                if need:
                    raise Rejected(f"CANNOT_BIND {soft['sku']} short by {need}")
                self.db.execute("UPDATE sku_reservations SET qty_soft = 0, status = 'BOUND' WHERE order_id = ? AND sku = ?",
                                (order_id, soft["sku"]))
            self.db.execute("UPDATE orders SET status = 'PLANNED' WHERE order_id = ?", (order_id,))
            self.db.execute("INSERT INTO order_status_history VALUES (?,?,?,?)", (order_id, "PLANNED", now, None))
        self._flush()
        return created

    def _create_task(self, *, order_id: Optional[str], task_type: TaskType, owner_zone: str, location_id: str,
                     graph_node: str, sku: Optional[str], qty: int, priority: str, deadline: Optional[float], now: float,
                     source_location: Optional[str] = None, caps: str = "PICKING", est_s: float = 20.0) -> dict:
        task_id = self._next("TASK", "tasks", "task_id")
        self.db.execute(
            "INSERT INTO tasks (task_id, order_id, task_type, state, priority, owner_zone, location_id, source_location, "
            "graph_node, sku, quantity, remaining_qty, required_caps, est_duration_s, deadline_sim, created_sim, updated_sim) "
            "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (task_id, order_id, task_type.value, "CREATED", priority, owner_zone, location_id, source_location, graph_node,
             sku, qty, qty, caps, est_s, deadline, now, now))
        self._history(task_id, None, "CREATED", self.actor, None, now)
        return self._set_state(self.task(task_id), S.AVAILABLE, self.actor, now, "VALIDATED")

    # ================================================================ workers (04)
    def update_worker(self, worker_id: str, now: float, status: Optional[str] = None, node: Optional[str] = None,
                      battery: Optional[float] = None, load: Optional[float] = None, zone: Optional[str] = None) -> None:
        """Telemetry written by the Worker Manager (04). Commitments (active_task_id) are NOT touched."""
        if not self.available:
            return
        sets, vals = ["last_seen_sim = ?"], [now]
        for col, v in (("status", status), ("location_node", node), ("battery", battery), ("load", load), ("zone_id", zone)):
            if v is not None:
                sets.append(f"{col} = ?")
                vals.append(str(v) if col in ("status", "zone_id") else v)
        self.db.execute(f"UPDATE worker_status SET {', '.join(sets)} WHERE worker_id = ?", (*vals, worker_id))

    def worker(self, worker_id: str) -> Optional[dict]:
        return self.db.one("SELECT w.*, s.* FROM workers w JOIN worker_status s USING (worker_id) WHERE worker_id = ?",
                           (worker_id,))

    # ================================================================ bid holds (C3)
    def place_hold(self, worker_id: str, task_id: str, zone: str, until: float, now: float) -> Optional[str]:
        """Hold a worker for one open bid. Returns hold_id, or None if the worker is busy or already held."""
        self._begin()
        with self.db.tx():
            self.db.execute("UPDATE bid_holds SET released = 1 WHERE worker_id = ? AND released = 0 AND until_sim <= ?",
                            (worker_id, now))
            busy = self.db.one("SELECT 1 AS x FROM task_assignments WHERE worker_id = ? AND released_sim IS NULL", (worker_id,))
            held = self.db.one("SELECT 1 AS x FROM bid_holds WHERE worker_id = ? AND released = 0", (worker_id,))
            if busy or held:
                return None
            hold_id = self._next("HOLD", "bid_holds", "hold_id", 6)
            self.db.execute("INSERT INTO bid_holds VALUES (?,?,?,?,?,0)", (hold_id, worker_id, task_id, str(zone), until))
        return hold_id

    def release_hold(self, worker_id: str, task_id: Optional[str] = None) -> None:
        if task_id:
            self.db.execute("UPDATE bid_holds SET released = 1 WHERE worker_id = ? AND task_id = ? AND released = 0",
                            (worker_id, task_id))
        else:
            self.db.execute("UPDATE bid_holds SET released = 1 WHERE worker_id = ? AND released = 0", (worker_id,))

    def expire_holds(self, now: float) -> int:
        return self.db.rowcount("UPDATE bid_holds SET released = 1 WHERE released = 0 AND until_sim <= ?", (now,))

    def record_bid(self, bid_id: str, task_id: str, bidder_zone: str, worker_id: str, components: dict,
                   cost_s: float, now: float) -> None:
        self.db.execute("INSERT INTO task_bids VALUES (?,?,?,?,?,?,0,?)",
                        (bid_id, task_id, str(bidder_zone), worker_id, json.dumps(components), cost_s, now))

    # ================================================================ advertising (07 C)
    def advertise(self, task_id: str, caller_zone: str, now: float) -> dict:
        self._begin()
        with self.db.tx():
            t = self._task_or_raise(task_id)
            self._owner(t, caller_zone)
            self._require(t, S.AVAILABLE)
            new = self._set_state(t, S.ADVERTISED, f"zone-agent-{caller_zone}", now, "ADVERTISED")
        self._flush()
        return new

    def first_bid(self, task_id: str, caller_zone: str, now: float) -> dict:
        self._begin()
        with self.db.tx():
            t = self._task_or_raise(task_id)
            self._owner(t, caller_zone)
            self._require(t, S.ADVERTISED)
            new = self._set_state(t, S.BIDDING, f"zone-agent-{caller_zone}", now, "FIRST_BID")
        self._flush()
        return new

    def no_bids(self, task_id: str, caller_zone: str, now: float) -> dict:
        self._begin()
        with self.db.tx():
            t = self._task_or_raise(task_id)
            self._owner(t, caller_zone)
            self._require(t, S.ADVERTISED, S.BIDDING)
            new = self._set_state(t, S.AVAILABLE, f"zone-agent-{caller_zone}", now, "NO_BIDS",
                                  extra={"hops": min(t["hops"] + 1, self.cfg["max_hops"])})
        self._flush()
        return new

    # ================================================================ reservation lifecycle
    def reserve_task(self, task_id: str, worker_id: str, caller_zone: Optional[str], expected_version: int,
                     now: float, bid_id: Optional[str] = None, actor: Optional[str] = None) -> str:
        """AVAILABLE/BIDDING -> RESERVED for one worker. CAS on the task AND on the worker."""
        self._begin()
        actor = actor or (f"zone-agent-{caller_zone}" if caller_zone else self.actor)
        with self.db.tx():
            t = self._task_or_raise(task_id)
            self._owner(t, caller_zone)
            if t["version"] != expected_version:
                raise Conflict(f"{task_id} is v{t['version']}, caller expected v{expected_version}")
            if S(t["state"]) not in (S.AVAILABLE, S.BIDDING):
                raise Rejected(f"NOT_RESERVABLE {task_id} is {t['state']}")
            w = self.worker(worker_id)
            if w is None or w["status"] in BLOCKED:
                raise Rejected(f"WORKER_UNAVAILABLE {worker_id}")
            self._safety_guard(t, worker_id)
            other = self.db.one("SELECT task_id FROM bid_holds WHERE worker_id = ? AND released = 0 AND until_sim > ? "
                                "AND task_id <> ?", (worker_id, now, task_id))
            if other:
                raise Rejected(f"WORKER_HELD {worker_id} holds a bid for {other['task_id']}")
            if self.db.rowcount("UPDATE worker_status SET active_task_id = ?, version = version + 1 "
                                "WHERE worker_id = ? AND active_task_id IS NULL", (task_id, worker_id)) != 1:
                raise Rejected(f"WORKER_BUSY {worker_id}")
            rsv = self._next("RSV", "task_assignments", "reservation_id", 6)
            lease = now + self.cfg["lease_reserved_s"]
            self.db.execute("INSERT INTO task_assignments (reservation_id, task_id, worker_id, owner_zone, bid_id, reserved_sim) "
                            "VALUES (?,?,?,?,?,?)", (rsv, task_id, worker_id, t["owner_zone"], bid_id, now))
            self.db.execute("UPDATE bid_holds SET released = 1 WHERE worker_id = ? AND released = 0", (worker_id,))
            if bid_id:
                self.db.execute("UPDATE task_bids SET won = 1 WHERE bid_id = ?", (bid_id,))
            self._set_state(t, S.RESERVED, actor, now, "BID_WON" if bid_id else "LOCAL",
                            extra={"assigned_worker": worker_id, "reservation_id": rsv, "lease_expires_sim": lease})
            losing = [r["bid_id"] for r in self.db.all("SELECT bid_id FROM task_bids WHERE task_id = ? AND won = 0", (task_id,))]
            self._pending.append((Event.TASK_RESERVED, TaskReserved(
                task_id=task_id, reservation_id=rsv, worker_id=worker_id, worker_zone=ZoneId(w["zone_id"]),
                owner_zone=ZoneId(t["owner_zone"]), lease_expires_sim=lease, losing_bids=losing), t["order_id"] or task_id))
        self._flush()
        return rsv

    def accept(self, task_id: str, reservation_id: str, worker_id: str, caller_zone: Optional[str], now: float) -> dict:
        """RESERVED -> ACCEPTED on the resource's CONFIRM. Starts the active lease; records a loan if cross-zone."""
        self._begin()
        with self.db.tx():
            t = self._task_or_raise(task_id)
            self._owner(t, caller_zone)
            self._require(t, S.RESERVED)
            if t["reservation_id"] != reservation_id or t["assigned_worker"] != worker_id:
                raise Rejected(f"STALE_RESERVATION {reservation_id} for {task_id}")
            if t["queued_after"]:
                raise Rejected(f"STILL_QUEUED {task_id} waits for {t['queued_after']}")
            if t["lease_expires_sim"] is not None and t["lease_expires_sim"] < now:
                raise Rejected(f"LEASE_EXPIRED {task_id}")
            new = self._set_state(t, S.ACCEPTED, f"zone-agent-{t['owner_zone']}", now, "CONFIRMED",
                                  extra={"lease_expires_sim": now + self.cfg["lease_active_s"]})
            if self._covering_stop(new, self.db.all("SELECT * FROM safety_stops")):
                new = self._hold(new, now)              # reserved before a stop: accepted straight into ON_HOLD
            self.db.execute("UPDATE task_assignments SET accepted_sim = ? WHERE reservation_id = ?", (now, reservation_id))
            w = self.worker(worker_id)
            covered = self.db.one("SELECT 1 AS x FROM worker_loans WHERE worker_id = ? AND status = 'ACTIVE' "
                                  "AND preemptive = 1 AND to_zone = ?", (worker_id, t["owner_zone"]))
            if w["home_zone"] != t["owner_zone"] and not covered:
                loan_id = self._next("LOAN", "worker_loans", "loan_id", 5)
                self.db.execute("UPDATE worker_loans SET status = 'ENDED', ends_sim = ? WHERE worker_id = ? AND status = 'ACTIVE'",
                                (now, worker_id))
                self.db.execute("INSERT INTO worker_loans VALUES (?,?,?,?,?,0,?,NULL,'ACTIVE')",
                                (loan_id, worker_id, w["home_zone"], t["owner_zone"], task_id, now))
                self._pending.append((Event.WORKER_LOANED, WorkerLoan(
                    loan_id=loan_id, worker_id=worker_id, from_zone=ZoneId(w["home_zone"]), to_zone=ZoneId(t["owner_zone"]),
                    task_id=task_id, sim_time=now), task_id))
        self._flush()
        return new

    def start(self, task_id: str, worker_id: str, caller_zone: Optional[str], now: float) -> dict:
        self._begin()
        with self.db.tx():
            t = self._task_or_raise(task_id)
            self._owner(t, caller_zone)
            self._require(t, S.ACCEPTED)
            if t["assigned_worker"] != worker_id:
                raise Rejected(f"NOT_ASSIGNEE {worker_id}")
            new = self._set_state(t, S.IN_PROGRESS, f"zone-agent-{t['owner_zone']}", now, "STARTED")
            if t["order_id"]:
                self.db.execute("UPDATE orders SET first_pick_sim = COALESCE(first_pick_sim, ?), "
                                "status = CASE WHEN status = 'PLANNED' THEN 'PICKING' ELSE status END WHERE order_id = ?",
                                (now, t["order_id"]))
        self._flush()
        return new

    def renew_lease(self, task_id: str, worker_id: str, now: float) -> float:
        """Called by the Resource Agent every lease_renew_s while ACCEPTED / IN_PROGRESS. A lease that has
        already run out is not revived, even before expire_leases has processed it: the task is no longer
        the worker's. The check and the update are one statement inside one transaction, so a concurrent
        expiry or reassignment cannot slip between them."""
        self._check_up()
        with self.db.tx():
            lease = now + self.cfg["lease_active_s"]
            n = self.db.rowcount(
                "UPDATE tasks SET lease_expires_sim = ? WHERE task_id = ? AND assigned_worker = ? "
                "AND state IN ('ACCEPTED', 'IN_PROGRESS') AND (lease_expires_sim IS NULL OR lease_expires_sim >= ?)",
                (lease, task_id, worker_id, now))
            if n != 1:
                t = self._task_or_raise(task_id)
                raise Rejected(f"CANNOT_RENEW {task_id} by {worker_id} in {t['state']} "
                               f"(lease to {t['lease_expires_sim']}, now {now})")
        return lease

    def confirm_line(self, task_id: str, worker_id: str, qty: int, now: float, key: Optional[str] = None) -> int:
        """Executor confirms qty units handled. Moves stock by task type. Idempotent with key.
        Returns the remaining quantity."""
        self._begin()
        with self.db.tx():
            prev = self._idempotent(key, "confirm_line", now, task_id, worker_id)
            if prev is not None:
                return prev.get("remaining", 0)
            t = self._task_or_raise(task_id)
            if t["assigned_worker"] != worker_id:
                raise Rejected(f"NOT_ASSIGNEE {worker_id} for {task_id}")
            if S(t["state"]) != S.IN_PROGRESS:
                raise Rejected(f"NOT_IN_PROGRESS {task_id} is {t['state']}")
            if qty <= 0 or qty > t["remaining_qty"]:
                raise Rejected(f"BAD_QTY {qty} (remaining {t['remaining_qty']})")
            ttype, sku = TaskType(t["task_type"]), t["sku"]
            if ttype == TaskType.PICKING:
                self._move(sku, t["location_id"], f"TOTE-{worker_id}", qty, release_reserved_at_src=True)
                self._txn(Tx.PICK, sku, qty, now, t["location_id"], f"TOTE-{worker_id}", t["order_id"], task_id, key,
                          Event.INVENTORY_PICKED)
                line = self.db.one("SELECT line FROM order_items WHERE order_id = ? AND sku = ?", (t["order_id"], sku))
                if line:
                    self.db.execute("UPDATE order_items SET picked_qty = picked_qty + ? WHERE order_id = ? AND line = ?",
                                    (qty, t["order_id"], line["line"]))
            elif ttype in (TaskType.RETURN_TO_STOCK, TaskType.TOTE_RECOVERY):
                self._move(sku, t["source_location"], t["location_id"], qty, release_reserved_at_src=False)
                self._txn(Tx.RETURN if ttype == TaskType.RETURN_TO_STOCK else Tx.MOVE, sku, qty, now,
                          t["source_location"], t["location_id"], t["order_id"], task_id, key)
            remaining = t["remaining_qty"] - qty
            picked = t["picked_qty"] + (qty if ttype == TaskType.PICKING else 0)
            n = self.db.rowcount("UPDATE tasks SET remaining_qty = ?, picked_qty = ?, version = version + 1, updated_sim = ? "
                                 "WHERE task_id = ? AND version = ?", (remaining, picked, now, task_id, t["version"]))
            if n != 1:
                raise Conflict(task_id)
            self._store_result(key, {"remaining": remaining})
        self._flush()
        return remaining

    def report_short(self, task_id: str, worker_id: str, missing: int, now: float, key: Optional[str] = None) -> Optional[str]:
        """The rack held `missing` fewer units than recorded. Adjust stock, re-bind the shortfall to
        another location, create a new pick task and a cycle count. Returns the new task id (or None)."""
        self._begin()
        with self.db.tx():
            prev = self._idempotent(key, "report_short", now, task_id, worker_id)
            if prev is not None:
                return prev.get("new_task")
            t = self._task_or_raise(task_id)
            self._require(t, S.IN_PROGRESS)
            if t["assigned_worker"] != worker_id or missing <= 0 or missing > t["remaining_qty"]:
                raise Rejected(f"BAD_SHORT_REPORT {task_id}")
            sku, loc = t["sku"], t["location_id"]
            n = self.db.rowcount("UPDATE inventory SET on_hand = on_hand - ?, reserved = reserved - ?, version = version + 1 "
                                 "WHERE sku = ? AND location_id = ? AND reserved >= ?", (missing, missing, sku, loc, missing))
            if n != 1:
                raise Rejected("SHORT_ADJUST_FAILED")
            self._txn(Tx.ADJUST, sku, -missing, now, loc, None, t["order_id"], task_id, None)
            self.db.execute("UPDATE tasks SET quantity = quantity - ?, remaining_qty = remaining_qty - ?, version = version + 1 "
                            "WHERE task_id = ?", (missing, missing, task_id))
            new_task_id, rebound = None, None
            cand = self.db.one(
                "SELECT i.location_id, i.version, l.zone_id, l.graph_node FROM inventory i JOIN locations l "
                "ON l.location_id = i.location_id WHERE i.sku = ? AND l.type IN ('RACK','SHELF') AND i.location_id <> ? "
                "AND i.on_hand - i.reserved >= ? ORDER BY i.on_hand - i.reserved DESC, i.location_id LIMIT 1", (sku, loc, missing))
            if cand:
                self.db.execute("UPDATE inventory SET reserved = reserved + ?, version = version + 1 WHERE sku = ? AND location_id = ?",
                                (missing, sku, cand["location_id"]))
                nt = self._create_task(order_id=t["order_id"], task_type=TaskType.PICKING, owner_zone=cand["zone_id"],
                                       location_id=cand["location_id"], graph_node=cand["graph_node"], sku=sku, qty=missing,
                                       priority=t["priority"], deadline=t["deadline_sim"], now=now)
                self._txn(Tx.BIND, sku, missing, now, cand["location_id"], None, t["order_id"], nt["task_id"], None,
                          Event.INVENTORY_BOUND)
                new_task_id, rebound = nt["task_id"], cand["location_id"]
            elif t["order_id"]:
                self.db.execute("UPDATE orders SET status = 'FAILED', reason = ? WHERE order_id = ?",
                                (f"SHORT_STOCK {sku}", t["order_id"]))
            loc_row = self.db.one("SELECT zone_id, graph_node FROM locations WHERE location_id = ?", (loc,))
            self._create_task(order_id=None, task_type=TaskType.CYCLE_COUNT, owner_zone=loc_row["zone_id"], location_id=loc,
                              graph_node=loc_row["graph_node"], sku=sku, qty=1, priority="LOW", deadline=None, now=now)
            self._pending.append((Event.SHORT_PICK, ShortPick(task_id=task_id, zone=ZoneId(loc_row["zone_id"]), sku=sku, location_id=loc,
                                                              expected=t["remaining_qty"], found=t["remaining_qty"] - missing,
                                                              rebound_location=rebound, new_task_id=new_task_id),
                                  t["order_id"] or task_id))
            self._store_result(key, {"new_task": new_task_id})
        self._flush()
        return new_task_id

    def complete(self, task_id: str, caller_zone: Optional[str], now: float) -> dict:
        """IN_PROGRESS -> COMPLETED. Requires remaining_qty == 0. Picked stock: tote -> staging."""
        self._begin()
        with self.db.tx():
            t = self._task_or_raise(task_id)
            self._owner(t, caller_zone)
            self._require(t, S.IN_PROGRESS)
            if t["remaining_qty"] != 0 and TaskType(t["task_type"]) != TaskType.CYCLE_COUNT:
                raise Rejected(f"NOT_DONE {task_id} remaining {t['remaining_qty']}")
            if TaskType(t["task_type"]) == TaskType.PICKING and t["picked_qty"] > 0:
                tote = f"TOTE-{t['assigned_worker']}"
                self._move(t["sku"], tote, STAGING, t["picked_qty"], release_reserved_at_src=False)
                self._txn(Tx.MOVE, t["sku"], t["picked_qty"], now, tote, STAGING, t["order_id"], task_id)
            new = self._set_state(t, S.COMPLETED, f"zone-agent-{t['owner_zone']}", now, "DONE",
                                  extra={"lease_expires_sim": None, "picked_qty": 0, "remaining_qty": 0})
            self._free_worker(t, now, "COMPLETED")
        self._flush()
        return new

    def _free_worker(self, t: dict, now: float, reason: str) -> None:
        if not t["assigned_worker"]:
            return
        wid = t["assigned_worker"]
        self.db.execute("UPDATE task_assignments SET released_sim = ?, release_reason = ? WHERE task_id = ? AND released_sim IS NULL",
                        (now, reason, t["task_id"]))
        ws = self.db.one("SELECT active_task_id, queued_task_id FROM worker_status WHERE worker_id = ?", (wid,))
        if ws and ws["active_task_id"] == t["task_id"]:
            nxt = self.db.one("SELECT task_id FROM task_assignments WHERE worker_id = ? AND released_sim IS NULL AND queued = 0 "
                              "ORDER BY seq LIMIT 1", (wid,))
            self.db.execute("UPDATE worker_status SET active_task_id = ?, version = version + 1 WHERE worker_id = ?",
                            (nxt["task_id"] if nxt else None, wid))
            if nxt is None:
                self._activate_queued(wid, now)
        elif ws and ws["queued_task_id"] == t["task_id"]:
            self.db.execute("UPDATE worker_status SET queued_task_id = NULL, version = version + 1 WHERE worker_id = ?", (wid,))
        loan = self.db.one("SELECT * FROM worker_loans WHERE worker_id = ? AND status = 'ACTIVE' AND task_id = ?",
                           (t["assigned_worker"], t["task_id"]))
        if loan:
            self.db.execute("UPDATE worker_loans SET status = 'ENDED', ends_sim = ? WHERE loan_id = ?", (now, loan["loan_id"]))
            self._pending.append((Event.WORKER_RETURNED, WorkerLoan(
                loan_id=loan["loan_id"], worker_id=loan["worker_id"], from_zone=ZoneId(loan["from_zone"]),
                to_zone=ZoneId(loan["to_zone"]), task_id=t["task_id"], sim_time=now), t["task_id"]))

    def release(self, task_id: str, caller_zone: Optional[str], now: float, reason: str, reassign: bool) -> dict:
        """RESERVED / ACCEPTED / IN_PROGRESS -> AVAILABLE (or FAILED past the reassign limit).
        Units already in the worker's tote get a TOTE_RECOVERY task; the task keeps only the remainder.
        reason PREEMPTED (URGENT work, 07 G) is allowed only for work that has not started."""
        self._begin()
        with self.db.tx():
            t = self._task_or_raise(task_id)
            if reason == "PREEMPTED":
                self._require(t, S.RESERVED, S.ACCEPTED)
            new = self._release(t, caller_zone, now, reason, reassign)
        self._flush()
        return new

    def _release(self, t: dict, caller_zone: Optional[str], now: float, reason: str, reassign: bool) -> dict:
        self._owner(t, caller_zone)
        if S(t["state"]) not in LEASED_STATES | {S.ON_HOLD}:
            raise Rejected(f"NOT_RELEASABLE {t['task_id']} is {t['state']}")
        worker = t["assigned_worker"]
        self._free_worker(t, now, reason)
        if t["picked_qty"] > 0 and worker:
            ws = self.db.one("SELECT location_node FROM worker_status WHERE worker_id = ?", (worker,))
            self._create_task(order_id=t["order_id"], task_type=TaskType.TOTE_RECOVERY, owner_zone=t["owner_zone"],
                              location_id=STAGING, source_location=f"TOTE-{worker}", graph_node=ws["location_node"],
                              sku=t["sku"], qty=t["picked_qty"], priority=t["priority"], deadline=t["deadline_sim"], now=now)
        t = self.task(t["task_id"])
        common = {"assigned_worker": None, "reservation_id": None, "lease_expires_sim": None, "queued_after": None,
                  "batch_id": None, "quantity": t["remaining_qty"] if t["picked_qty"] else t["quantity"], "picked_qty": 0}
        if reassign and t["reassign_count"] + 1 > self.cfg["reassign_limit"]:
            return self._fail(t, now, "REASSIGN_LIMIT_REACHED", common)
        return self._set_state(t, S.AVAILABLE, f"zone-agent-{t['owner_zone']}", now, reason, extra=common, reassign=reassign)

    def _fail(self, t: dict, now: float, reason: str, extra: Optional[dict] = None) -> dict:
        if t["remaining_qty"] and t["task_type"] == TaskType.PICKING.value:
            self.db.execute("UPDATE inventory SET reserved = reserved - ?, version = version + 1 WHERE sku = ? AND location_id = ?",
                            (t["remaining_qty"], t["sku"], t["location_id"]))
            self._txn(Tx.RELEASE, t["sku"], t["remaining_qty"], now, t["location_id"], None, t["order_id"], t["task_id"],
                      None, Event.INVENTORY_RELEASED)
        new = self._set_state(t, S.FAILED, self.actor, now, reason, extra=extra)
        if t["order_id"]:
            self.db.execute("UPDATE orders SET status = 'FAILED', reason = ? WHERE order_id = ? AND status NOT IN "
                            "('CANCELLED','DISPATCHED')", (f"{t['task_id']} {reason}", t["order_id"]))
        return new

    def decline(self, task_id: str, reservation_id: str, worker_id: str, caller_zone: Optional[str], now: float) -> dict:
        """Resource declined an AWARD: back to AVAILABLE without counting a reassignment."""
        t = self._task_or_raise(task_id)
        if t["reservation_id"] != reservation_id or t["assigned_worker"] != worker_id:
            raise Rejected(f"STALE_RESERVATION {reservation_id}")
        return self.release(task_id, caller_zone, now, "DECLINED", reassign=False)

    def expire_leases(self, now: float) -> list[dict]:
        """Lease-expiry job (component 10). Run every tick."""
        if not self.available:
            return []
        out = []
        for t in self.db.all("SELECT * FROM tasks WHERE state IN ('RESERVED','ACCEPTED','IN_PROGRESS') "
                             "AND lease_expires_sim IS NOT NULL AND lease_expires_sim < ?", (now,)):
            self._begin()
            try:
                with self.db.tx():
                    self._pending.append((Event.LEASE_EXPIRED, LeaseEvent(
                        task_id=t["task_id"], owner_zone=ZoneId(t["owner_zone"]), worker_id=t["assigned_worker"] or "", reservation_id=t["reservation_id"],
                        lease_expires_sim=t["lease_expires_sim"], remaining_qty=t["remaining_qty"]), t["order_id"] or t["task_id"]))
                    out.append(self._release(t, None, now, "LEASE_EXPIRED", reassign=True))
            except Conflict:
                self._pending = []
                continue
            self._flush()
        return out

    def grant_outage_grace(self, now: float) -> int:
        """After a ledger outage, nobody could renew: give every leased task a fresh lease so the
        outage is not mistaken for silent workers. Returns the number of tasks extended."""
        return self.db.rowcount("UPDATE tasks SET lease_expires_sim = ? WHERE state IN ('RESERVED','ACCEPTED','IN_PROGRESS') "
                                "AND queued_after IS NULL", (now + self.cfg["lease_active_s"],))

    # ================================================================ look-ahead, batches, pre-emption (07 A1/A2/G)
    def _activate_queued(self, worker_id: str, now: float) -> Optional[str]:
        """The worker's live work is done: its queued task becomes live and its RESERVED lease starts now."""
        ws = self.db.one("SELECT queued_task_id FROM worker_status WHERE worker_id = ?", (worker_id,))
        qid = ws and ws["queued_task_id"]
        if not qid:
            return None
        q = self.task(qid)
        self.db.execute("UPDATE worker_status SET active_task_id = ?, queued_task_id = NULL, version = version + 1 "
                        "WHERE worker_id = ?", (qid, worker_id))
        self.db.execute("UPDATE task_assignments SET queued = 0 WHERE task_id = ? AND released_sim IS NULL", (qid,))
        lease = now + self.cfg["lease_reserved_s"]
        self.db.execute("UPDATE tasks SET queued_after = NULL, lease_expires_sim = ?, version = version + 1, updated_sim = ? "
                        "WHERE task_id = ?", (lease, now, qid))
        self._history(qid, q["state"], q["state"], self.actor, "QUEUE_ACTIVATED", now)
        self._pending.append((Event.TASK_RESERVED, TaskReserved(
            task_id=qid, reservation_id=q["reservation_id"], worker_id=worker_id, worker_zone=ZoneId(q["owner_zone"]),
            owner_zone=ZoneId(q["owner_zone"]), lease_expires_sim=lease), q["order_id"] or qid))
        return qid

    def activate_next(self, worker_id: str, now: float) -> Optional[str]:
        """Public form of the activation complete() performs (for tools and tests)."""
        self._begin()
        with self.db.tx():
            ws = self.db.one("SELECT active_task_id FROM worker_status WHERE worker_id = ?", (worker_id,))
            if ws and ws["active_task_id"]:
                raise Rejected(f"WORKER_BUSY {worker_id}")
            qid = self._activate_queued(worker_id, now)
        self._flush()
        return qid

    def reserve_next(self, task_id: str, worker_id: str, caller_zone: Optional[str], expected_version: int,
                     now: float) -> str:
        """AVAILABLE -> RESERVED behind the worker's live task (look-ahead, 07 A1). The lease starts only
        when the live task finishes (activation); a worker holds one live task plus at most one queued."""
        self._begin()
        with self.db.tx():
            t = self._task_or_raise(task_id)
            self._owner(t, caller_zone)
            if t["version"] != expected_version:
                raise Conflict(f"{task_id} is v{t['version']}, caller expected v{expected_version}")
            self._require(t, S.AVAILABLE)
            w = self.worker(worker_id)
            if w is None or w["status"] in BLOCKED:
                raise Rejected(f"WORKER_UNAVAILABLE {worker_id}")
            self._safety_guard(t, worker_id)
            live = w["active_task_id"]
            if not live:
                raise Rejected(f"NOT_BUSY {worker_id}: use reserve_task")
            if w["queued_task_id"]:
                raise Rejected(f"QUEUE_FULL {worker_id}")
            lt = self.task(live)
            if lt is None or lt["batch_id"] or S(lt["state"]) not in LEASED_STATES:
                raise Rejected(f"NOT_QUEUEABLE behind {live}")
            if self.db.one("SELECT 1 AS x FROM bid_holds WHERE worker_id = ? AND released = 0 AND until_sim > ?", (worker_id, now)):
                raise Rejected(f"WORKER_HELD {worker_id}")
            if self.db.rowcount("UPDATE worker_status SET queued_task_id = ?, version = version + 1 WHERE worker_id = ? "
                                "AND queued_task_id IS NULL AND active_task_id = ?", (task_id, worker_id, live)) != 1:
                raise Conflict(f"worker {worker_id} changed")
            rsv = self._next("RSV", "task_assignments", "reservation_id", 6)
            self.db.execute("INSERT INTO task_assignments (reservation_id, task_id, worker_id, owner_zone, queued, reserved_sim) "
                            "VALUES (?,?,?,?,1,?)", (rsv, task_id, worker_id, t["owner_zone"], now))
            self._set_state(t, S.RESERVED, f"zone-agent-{caller_zone}" if caller_zone else self.actor, now, "QUEUED",
                            extra={"assigned_worker": worker_id, "reservation_id": rsv, "lease_expires_sim": None,
                                   "queued_after": live})
            self._pending.append((Event.TASK_RESERVED, TaskReserved(
                task_id=task_id, reservation_id=rsv, worker_id=worker_id, worker_zone=ZoneId(w["zone_id"]),
                owner_zone=ZoneId(t["owner_zone"]), lease_expires_sim=None, queued=True), t["order_id"] or task_id))
        self._flush()
        return rsv

    def reserve_batch(self, task_ids: list[str], worker_id: str, caller_zone: Optional[str], versions: list[int],
                      now: float, sequence: Optional[list[str]] = None, route_time_s: float = 0.0) -> tuple[str, list[str]]:
        """Reserve a pick batch for one idle worker, ALL OR NOTHING: one CAS per task in one transaction
        (07 F). task_ids are in pick sequence. Returns (batch_id, reservation ids)."""
        if len(task_ids) != len(versions) or not task_ids or len(set(task_ids)) != len(task_ids):
            raise Rejected("BAD_BATCH")
        self._begin()
        with self.db.tx():
            w = self.worker(worker_id)
            if w is None or w["status"] in BLOCKED:
                raise Rejected(f"WORKER_UNAVAILABLE {worker_id}")
            if self.db.one("SELECT 1 AS x FROM bid_holds WHERE worker_id = ? AND released = 0 AND until_sim > ?", (worker_id, now)):
                raise Rejected(f"WORKER_HELD {worker_id}")
            rows = []
            for tid, v in zip(task_ids, versions):
                t = self._task_or_raise(tid)
                self._owner(t, caller_zone)
                if t["version"] != v:
                    raise Conflict(f"{tid} is v{t['version']}, caller expected v{v}")
                self._require(t, S.AVAILABLE)
                self._safety_guard(t, worker_id)
                rows.append(t)
            if self.db.rowcount("UPDATE worker_status SET active_task_id = ?, version = version + 1 WHERE worker_id = ? "
                                "AND active_task_id IS NULL AND queued_task_id IS NULL", (task_ids[0], worker_id)) != 1:
                raise Rejected(f"WORKER_BUSY {worker_id}")
            batch_id = self._next("BATCH", "batches", "batch_id", 5)
            zone = rows[0]["owner_zone"]
            self.db.execute("INSERT INTO batches VALUES (?,?,?,?,?)", (batch_id, zone, ",".join(task_ids),
                                                                       json.dumps(sequence or task_ids), route_time_s))
            lease = now + self.cfg["lease_reserved_s"]
            actor = f"zone-agent-{caller_zone}" if caller_zone else self.actor
            rsvs = []
            for seq, t in enumerate(rows):
                rsv = self._next("RSV", "task_assignments", "reservation_id", 6)
                self.db.execute("INSERT INTO task_assignments (reservation_id, task_id, worker_id, owner_zone, batch_id, seq, "
                                "reserved_sim) VALUES (?,?,?,?,?,?,?)", (rsv, t["task_id"], worker_id, zone, batch_id, seq, now))
                self._set_state(t, S.RESERVED, actor, now, "BATCH",
                                extra={"assigned_worker": worker_id, "reservation_id": rsv, "lease_expires_sim": lease,
                                       "batch_id": batch_id})
                self._pending.append((Event.TASK_RESERVED, TaskReserved(
                    task_id=t["task_id"], reservation_id=rsv, worker_id=worker_id, worker_zone=ZoneId(w["zone_id"]),
                    owner_zone=ZoneId(zone), lease_expires_sim=lease, batch_id=batch_id), t["order_id"] or t["task_id"]))
                rsvs.append(rsv)
            self.db.execute("UPDATE bid_holds SET released = 1 WHERE worker_id = ? AND released = 0", (worker_id,))
        self._flush()
        return batch_id, rsvs

    def preempt(self, task_id: str, caller_zone: Optional[str], now: float) -> dict:
        """URGENT work takes the worker of a task that has NOT started (RESERVED / ACCEPTED only).
        The task goes back to AVAILABLE without counting a reassignment."""
        return self.release(task_id, caller_zone, now, "PREEMPTED", reassign=False)

    # ================================================================ movement slots (08, invariant 5)
    def slot_capacities(self) -> dict[str, int]:
        """The places that take a limited number of movers, and how many (static once seeded)."""
        return {r["node"]: int(r["capacity"]) for r in self.db.all("SELECT node, capacity FROM movement_slots")}

    def reserve_slot(self, node: str, worker_id: str, now: float, force: bool = False) -> Optional[float]:
        """Reserve `node` for the mover from now for slot_hold_s, or renew a reservation it already holds.
        Returns the new expiry, or None while the slot is full: the wait is then recorded, so that a cycle
        of waits can be found (wait_cycle). `force` records a mover that already stands there, after an
        outage or a restart, even over capacity. A place that is not a slot needs no reservation."""
        self._check_up()
        hold = self.cfg["slot_hold_s"]
        with self.db.tx():
            cap = self.db.scalar("SELECT capacity FROM movement_slots WHERE node = ?", (node,))
            if cap is None:
                return now + hold
            # Taking the slot row first serialises concurrent reservers of this slot on PostgreSQL too.
            self.db.execute("UPDATE movement_slots SET version = version + 1 WHERE node = ?", (node,))
            # A reservation that ran out is over, even if expire_slots has not run yet (it does not while the
            # ledger is down): close it now, so a new one never sits beside it.
            self.db.execute("UPDATE movement_reservations SET released_sim = expires_sim WHERE node = ? "
                            "AND released_sim IS NULL AND expires_sim < ?", (node, now))
            mine = self.db.one("SELECT reservation_id FROM movement_reservations WHERE node = ? AND worker_id = ? "
                               "AND released_sim IS NULL AND expires_sim >= ?", (node, worker_id, now))
            if mine is not None:
                self.db.execute("UPDATE movement_reservations SET expires_sim = ? WHERE reservation_id = ?",
                                (now + hold, mine["reservation_id"]))
            else:
                taken = self.db.scalar("SELECT COUNT(*) FROM movement_reservations WHERE node = ? AND worker_id <> ? "
                                       "AND released_sim IS NULL AND expires_sim >= ?", (node, worker_id, now)) or 0
                if taken >= cap and not force:
                    self.db.execute(
                        "INSERT INTO movement_waits (worker_id, node, since_sim, seen_sim) VALUES (?, ?, ?, ?) "
                        "ON CONFLICT (worker_id) DO UPDATE SET seen_sim = excluded.seen_sim, "
                        "since_sim = CASE WHEN movement_waits.node = excluded.node THEN movement_waits.since_sim "
                        "ELSE excluded.since_sim END, node = excluded.node", (worker_id, node, now, now))
                    return None
                rid = self._next("SLOT", "movement_reservations", "reservation_id", 7)
                self.db.execute("INSERT INTO movement_reservations (reservation_id, node, worker_id, from_sim, expires_sim) "
                                "VALUES (?, ?, ?, ?, ?)", (rid, node, worker_id, now, now + hold))
            self.db.execute("DELETE FROM movement_waits WHERE worker_id = ?", (worker_id,))
        return now + hold

    def release_slots(self, worker_id: str, now: float, keep: Iterable[str] = ()) -> int:
        """Release every slot the mover holds except those in `keep` (where it stands, and a slot it is
        about to enter), and forget its wait."""
        self._check_up()
        keep = sorted(set(keep)) or [""]
        with self.db.tx():
            n = self.db.rowcount("UPDATE movement_reservations SET released_sim = ? WHERE worker_id = ? AND "
                                 f"released_sim IS NULL AND node NOT IN ({', '.join('?' * len(keep))})",
                                 (now, worker_id, *keep))
            self.db.execute("DELETE FROM movement_waits WHERE worker_id = ?", (worker_id,))
        return n

    def clear_wait(self, worker_id: str) -> None:
        """The mover no longer waits (it re-routed, or its task ended): it is not part of a cycle any more."""
        self._check_up()
        with self.db.tx():
            self.db.execute("DELETE FROM movement_waits WHERE worker_id = ?", (worker_id,))

    def expire_slots(self, now: float) -> int:
        """Run every tick (core services): a reservation nobody renewed lapses; stale waits are dropped."""
        if not self.available:
            return 0
        with self.db.tx():
            n = self.db.rowcount("UPDATE movement_reservations SET released_sim = expires_sim "
                                 "WHERE released_sim IS NULL AND expires_sim < ?", (now,))
            self.db.execute("DELETE FROM movement_waits WHERE seen_sim < ?", (now - self.cfg["slot_hold_s"],))
        return n

    def wait_cycle(self, worker_id: str, now: float) -> list[str]:
        """The movers in a cycle of waits through `worker_id`, or []: each waits for a full slot that the
        next one holds, so none of them can move until one steps aside (a deadlock)."""
        self._check_up()
        waits = {r["worker_id"]: r["node"] for r in self.db.all(
            "SELECT worker_id, node FROM movement_waits WHERE seen_sim >= ?", (now - self.cfg["slot_hold_s"],))}
        if worker_id not in waits:
            return []
        holders: dict[str, list[str]] = {}
        for r in self.db.all("SELECT node, worker_id FROM movement_reservations WHERE released_sim IS NULL "
                             "AND expires_sim >= ? ORDER BY worker_id", (now,)):
            holders.setdefault(r["node"], []).append(r["worker_id"])

        def search(w: str, path: list[str]) -> list[str]:
            for h in holders.get(waits.get(w, ""), []):
                if h == worker_id:
                    return path
                if h not in path and h in waits:
                    found = search(h, path + [h])
                    if found:
                        return found
            return []
        return search(worker_id, [worker_id])

    # ================================================================ pre-emptive loans (10.1, 12.9)
    def start_loan(self, worker_id: str, from_zone: str, to_zone: str, now: float, preemptive: bool = True) -> str:
        """Lend an IDLE worker to a neighbour before its forecast spike (no task yet)."""
        self._begin()
        with self.db.tx():
            w = self.worker(worker_id)
            if w is None or w["status"] in BLOCKED:
                raise Rejected(f"WORKER_UNAVAILABLE {worker_id}")
            if w["home_zone"] != str(from_zone) or str(from_zone) == str(to_zone):
                raise Rejected(f"NOT_LENDABLE {worker_id} home {w['home_zone']} from {from_zone} to {to_zone}")
            if w["active_task_id"] or w["queued_task_id"]:
                raise Rejected(f"WORKER_BUSY {worker_id}")
            if self.db.one("SELECT 1 AS x FROM worker_loans WHERE worker_id = ? AND status = 'ACTIVE'", (worker_id,)):
                raise Rejected(f"ON_LOAN {worker_id}")
            if self.db.one("SELECT 1 AS x FROM bid_holds WHERE worker_id = ? AND released = 0 AND until_sim > ?", (worker_id, now)):
                raise Rejected(f"WORKER_HELD {worker_id}")
            loan_id = self._next("LOAN", "worker_loans", "loan_id", 5)
            self.db.execute("INSERT INTO worker_loans VALUES (?,?,?,?,NULL,?,?,NULL,'ACTIVE')",
                            (loan_id, worker_id, str(from_zone), str(to_zone), int(preemptive), now))
            self.db.execute("UPDATE worker_status SET zone_id = ?, version = version + 1 WHERE worker_id = ?", (str(to_zone), worker_id))
            self._pending.append((Event.WORKER_LOANED, WorkerLoan(
                loan_id=loan_id, worker_id=worker_id, from_zone=ZoneId(from_zone), to_zone=ZoneId(to_zone), task_id=None,
                preemptive=preemptive, sim_time=now), worker_id))
        self._flush()
        return loan_id

    def end_loan(self, loan_id: str, now: float) -> dict:
        self._begin()
        with self.db.tx():
            loan = self.db.one("SELECT * FROM worker_loans WHERE loan_id = ?", (loan_id,))
            if loan is None or loan["status"] != "ACTIVE":
                raise Rejected(f"NO_ACTIVE_LOAN {loan_id}")
            self.db.execute("UPDATE worker_loans SET status = 'ENDED', ends_sim = ? WHERE loan_id = ?", (now, loan_id))
            # the mirror of start_loan: an idle worker belongs to its home zone again at once; a busy one
            # finishes its task first and the Worker Manager updates the zone from its next status report
            self.db.execute("UPDATE worker_status SET zone_id = (SELECT home_zone FROM workers w WHERE w.worker_id = "
                            "worker_status.worker_id), version = version + 1 WHERE worker_id = ? AND active_task_id IS NULL "
                            "AND queued_task_id IS NULL", (loan["worker_id"],))
            self._pending.append((Event.WORKER_RETURNED, WorkerLoan(
                loan_id=loan_id, worker_id=loan["worker_id"], from_zone=ZoneId(loan["from_zone"]),
                to_zone=ZoneId(loan["to_zone"]), task_id=loan["task_id"], preemptive=bool(loan["preemptive"]),
                sim_time=now), loan["worker_id"]))
        self._flush()
        return loan

    def active_loans(self, from_zone: Optional[str] = None, preemptive: Optional[bool] = None) -> list[dict]:
        q, a = "SELECT * FROM worker_loans WHERE status = 'ACTIVE'", []
        if from_zone is not None:
            q, a = q + " AND from_zone = ?", a + [str(from_zone)]
        if preemptive is not None:
            q, a = q + " AND preemptive = ?", a + [int(preemptive)]
        return self.db.all(q + " ORDER BY loan_id", a)

    # ================================================================ read models for signalling (06 S4)
    def zone_stock(self, zone: str) -> list[dict]:
        """Read-only stock of a zone's storage locations: sku, location_id, on_hand, reserved, reorder_min."""
        self._check_up()
        return self.db.all("SELECT i.sku, i.location_id, i.on_hand, i.reserved, p.reorder_min FROM inventory i "
                           "JOIN locations l ON l.location_id = i.location_id JOIN products p ON p.sku = i.sku "
                           "WHERE l.zone_id = ? AND l.type IN ('RACK','SHELF') ORDER BY i.sku, i.location_id", (str(zone),))

    # ================================================================ safety
    # Active stops live in safety_stops: the database is the authority (spec 16, rule 6). The Safety
    # Layer writes them; every reservation command refuses a task or worker that a stop covers, and
    # apply_safety() holds / resumes leased tasks so the database always matches the active stops.
    def active_stops(self) -> list[dict]:
        self._check_up()
        return self.db.all("SELECT * FROM safety_stops ORDER BY stop_key")

    @staticmethod
    def stop_covers(stop: Mapping, *, zone: Optional[str] = None, node: Optional[str] = None,
                    worker: Optional[str] = None) -> bool:
        """A stop with no target, or scope ALL, covers everything."""
        scope, target = stop["scope"], stop["target"]
        if scope == "ALL" or not target:
            return True
        return ((scope == "ZONE" and target == zone) or (scope == "AISLE" and target == node)
                or (scope == "RESOURCE" and target == worker))

    def _covering_stop(self, t: Mapping, stops: list[dict], worker_id: Optional[str] = None) -> Optional[str]:
        """Key of the first stop covering the task's location, its worker, or where that worker stands."""
        if not stops:
            return None
        loc = self.db.one("SELECT zone_id FROM locations WHERE location_id = ?", (t["graph_node"],))
        places = [(loc["zone_id"] if loc else t["owner_zone"], t["graph_node"], t["assigned_worker"])]
        for wid in {worker_id, t["assigned_worker"]} - {None}:
            ws = self.db.one("SELECT s.zone_id, s.location_node, l.zone_id AS at_zone FROM worker_status s "
                             "LEFT JOIN locations l ON l.location_id = s.location_node WHERE s.worker_id = ?", (wid,))
            if ws is None:
                places.append((None, None, wid))
                continue
            places.append((ws["zone_id"], ws["location_node"], wid))
            if ws["at_zone"] and ws["at_zone"] != ws["zone_id"]:
                places.append((ws["at_zone"], None, None))    # the zone it physically stands in
        for s in stops:
            if any(self.stop_covers(s, zone=z, node=n, worker=w) for z, n, w in places):
                return s["stop_key"]
        return None

    def _safety_guard(self, t: Mapping, worker_id: str) -> None:
        key = self._covering_stop(t, self.db.all("SELECT * FROM safety_stops"), worker_id)
        if key:
            raise Rejected(f"SAFETY_STOP {key} covers {t['task_id']} or {worker_id}")

    def safety_stop(self, scope: str, target: Optional[str], reason: str, now: float) -> list[str]:
        """Record a stop (idempotent per target) and hold the leased tasks it covers. Returns held task ids."""
        self._check_up()
        key = safety_key({"scope": str(scope), "target": target})
        held = []
        self._begin()
        with self.db.tx():                              # the stop and its holds commit together: a pick
            if self.db.one("SELECT stop_key FROM safety_stops WHERE stop_key = ?", (key,)) is None:   # racing it
                self.db.execute("INSERT INTO safety_stops VALUES (?,?,?,?,?)", (key, str(scope), target, reason, now))
            stops = self.db.all("SELECT * FROM safety_stops")     # loses its CAS
            for t in self.db.all("SELECT * FROM tasks WHERE state IN ('ACCEPTED','IN_PROGRESS') ORDER BY task_id"):
                if self._covering_stop(t, stops):
                    try:
                        self._hold(t, now)              # a failed CAS writes nothing; apply_safety retries
                        held.append(t["task_id"])
                    except (Conflict, Rejected):
                        continue
        self._flush()
        return held

    def safety_clear(self, scope: str, target: Optional[str], now: float) -> list[str]:
        """Remove a stop and resume the tasks no other stop still covers. Returns resumed task ids."""
        self._check_up()
        key = safety_key({"scope": str(scope), "target": target})
        with self.db.tx():
            self.db.execute("DELETE FROM safety_stops WHERE stop_key = ?", (key,))
        return self.apply_safety(now)[1]

    def apply_safety(self, now: float) -> tuple[list[str], list[str]]:
        """Reconcile tasks with the active stops: hold covered ACCEPTED / IN_PROGRESS tasks, resume
        ON_HOLD tasks no stop covers any more. Run every tick (tasks may be accepted after a stop).
        Returns (held, resumed)."""
        if not self.available:
            return [], []
        stops = self.db.all("SELECT * FROM safety_stops")
        held, resumed = [], []
        states = "('ACCEPTED','IN_PROGRESS','ON_HOLD')" if stops else "('ON_HOLD')"     # no stop: only resumes to do
        for t in self.db.all(f"SELECT * FROM tasks WHERE state IN {states} ORDER BY task_id"):
            covered = self._covering_stop(t, stops) is not None
            try:
                if covered and t["state"] != "ON_HOLD":
                    self.hold_for_safety(t["task_id"], now)
                    held.append(t["task_id"])
                elif not covered and t["state"] == "ON_HOLD":
                    self.resume_after_safety(t["task_id"], now)
                    resumed.append(t["task_id"])
            except (Conflict, Rejected):
                continue                                   # changed meanwhile: the next tick reconciles it
        return held, resumed

    def hold_for_safety(self, task_id: str, now: float) -> dict:
        self._begin()
        with self.db.tx():
            new = self._hold(self._task_or_raise(task_id), now)
        self._flush()
        return new

    def _hold(self, t: dict, now: float) -> dict:
        self._require(t, S.ACCEPTED, S.IN_PROGRESS)
        remaining = max(0.0, (t["lease_expires_sim"] or now) - now)
        return self._set_state(t, S.ON_HOLD, "safety-layer", now, "SAFETY_STOP",
                               extra={"lease_paused_s": remaining, "hold_return_state": t["state"], "lease_expires_sim": None})

    def resume_after_safety(self, task_id: str, now: float) -> dict:
        self._begin()
        with self.db.tx():
            t = self._task_or_raise(task_id)
            self._require(t, S.ON_HOLD)
            back = S(t["hold_return_state"])
            new = self._set_state(t, back, "safety-layer", now, "SAFETY_CLEAR",
                                  extra={"lease_expires_sim": now + max(t["lease_paused_s"] or 0.0, self.cfg["lease_renew_s"]),
                                         "lease_paused_s": None, "hold_return_state": None})
        self._flush()
        return new

    # ================================================================ cancellation (03, M9)
    def cancel_order(self, order_id: str, now: float, reason: str = "CUSTOMER_REQUEST") -> list[str]:
        """Cancel every open task; release bound stock; picked units go back with RETURN_TO_STOCK tasks."""
        self._begin()
        returns: list[str] = []
        with self.db.tx():
            order = self.db.one("SELECT * FROM orders WHERE order_id = ?", (order_id,))
            if order is None or order["status"] in ("CANCELLED", "DISPATCHED", "REJECTED"):
                raise Rejected(f"NOT_CANCELLABLE {order_id}")
            for t in self.db.all("SELECT * FROM tasks WHERE order_id = ? ORDER BY task_id", (order_id,)):
                state, ttype = S(t["state"]), TaskType(t["task_type"])
                if is_final(state):
                    if state == S.COMPLETED and ttype in (TaskType.PICKING, TaskType.TOTE_RECOVERY) and t["quantity"] > 0:
                        returns.append(self._return_task(t, STAGING, t["quantity"], now))
                    continue
                if ttype == TaskType.PICKING and t["remaining_qty"]:
                    self.db.execute("UPDATE inventory SET reserved = reserved - ?, version = version + 1 WHERE sku = ? AND location_id = ?",
                                    (t["remaining_qty"], t["sku"], t["location_id"]))
                    self._txn(Tx.RELEASE, t["sku"], t["remaining_qty"], now, t["location_id"], None, order_id, t["task_id"],
                              None, Event.INVENTORY_RELEASED)
                if t["picked_qty"] and t["assigned_worker"]:
                    returns.append(self._return_task(t, f"TOTE-{t['assigned_worker']}", t["picked_qty"], now))
                if ttype == TaskType.TOTE_RECOVERY and t["remaining_qty"]:
                    returns.append(self._return_task(t, t["source_location"], t["remaining_qty"], now))
                self._free_worker(t, now, "CANCELLED")
                self._set_state(self.task(t["task_id"]), S.CANCELLED, self.actor, now, "ORDER_CANCELLED",
                                extra={"assigned_worker": None, "lease_expires_sim": None, "picked_qty": 0,
                                       "queued_after": None})
            self.db.execute("UPDATE sku_reservations SET qty_soft = 0, status = 'RELEASED' WHERE order_id = ? AND status = 'SOFT'",
                            (order_id,))
            self.db.execute("UPDATE orders SET status = 'CANCELLED', reason = ? WHERE order_id = ?", (reason, order_id))
            self.db.execute("INSERT INTO order_status_history VALUES (?,?,?,?)", (order_id, "CANCELLED", now, reason))
        self._flush()
        return returns

    def _return_task(self, t: dict, source: str, qty: int, now: float) -> str:
        home = t["location_id"] if t["task_type"] == TaskType.PICKING.value else self._home_location(t["sku"])
        loc = self.db.one("SELECT zone_id, graph_node FROM locations WHERE location_id = ?", (home,))
        rt = self._create_task(order_id=t["order_id"], task_type=TaskType.RETURN_TO_STOCK, owner_zone=loc["zone_id"],
                               location_id=home, source_location=source, graph_node=loc["graph_node"], sku=t["sku"],
                               qty=qty, priority="LOW", deadline=None, now=now)
        self._pending.append((Event.RETURN_TO_STOCK_CREATED, ReturnToStockCreated(
            order_id=t["order_id"], task_id=rt["task_id"], sku=t["sku"], quantity=qty, from_location=source,
            to_location=home), t["order_id"]))
        return rt["task_id"]

    def _home_location(self, sku: str) -> str:
        r = self.db.one("SELECT i.location_id FROM inventory i JOIN locations l ON l.location_id = i.location_id "
                        "WHERE i.sku = ? AND l.type = 'RACK' ORDER BY i.location_id LIMIT 1", (sku,))
        return r["location_id"]

    # ================================================================ fulfilment / dispatch (11, 23 stub)
    def order_ready(self, order_id: str) -> bool:
        lines = self.db.all("SELECT quantity, picked_qty FROM order_items WHERE order_id = ?", (order_id,))
        open_tasks = self.db.scalar("SELECT COUNT(*) FROM tasks WHERE order_id = ? AND task_type IN ('PICKING','TOTE_RECOVERY') "
                                    "AND state NOT IN ('COMPLETED','CANCELLED','FAILED')", (order_id,))
        return bool(lines) and open_tasks == 0 and all(l["picked_qty"] >= l["quantity"] for l in lines)

    def mark_ready(self, order_id: str, now: float) -> bool:
        n = self.db.rowcount("UPDATE orders SET status = 'READY_FOR_DISPATCH', ready_sim = ? WHERE order_id = ? AND status IN "
                             "('PLANNED','PICKING','PARTIALLY_PICKED','CONSOLIDATING','PACKING')", (now, order_id))
        if n:
            self.db.execute("INSERT INTO order_status_history VALUES (?,?,?,?)", (order_id, "READY_FOR_DISPATCH", now, None))
        return bool(n)

    def dispatch_order(self, order_id: str, now: float) -> None:
        self._begin()
        with self.db.tx():
            o = self.db.one("SELECT status FROM orders WHERE order_id = ?", (order_id,))
            if not o or o["status"] != "READY_FOR_DISPATCH":
                raise Rejected(f"NOT_READY {order_id}")
            for l in self.db.all("SELECT sku, quantity FROM order_items WHERE order_id = ?", (order_id,)):
                if self.db.rowcount("UPDATE inventory SET on_hand = on_hand - ?, version = version + 1 WHERE sku = ? "
                                    "AND location_id = ? AND on_hand - reserved >= ?", (l["quantity"], l["sku"], STAGING, l["quantity"])) != 1:
                    raise Rejected(f"STAGING_SHORT {l['sku']}")
                self._txn(Tx.DISPATCH, l["sku"], l["quantity"], now, STAGING, None, order_id)
            self.db.execute("UPDATE orders SET status = 'DISPATCHED', dispatched_sim = ? WHERE order_id = ?", (now, order_id))
        self._flush()

    # ================================================================ custody (12) and facts (rule 12)
    def take_custody(self, from_zone: str, to_zone: str, now: float) -> list[str]:
        """Move a failed zone's WAITING tasks (never its in-progress ones) to a neighbour."""
        self._begin()
        moved = []
        with self.db.tx():
            for t in self.db.all("SELECT * FROM tasks WHERE owner_zone = ? AND state IN ('AVAILABLE','ADVERTISED','BIDDING')",
                                 (from_zone,)):
                n = self.db.rowcount("UPDATE tasks SET owner_zone = ?, state = 'AVAILABLE', version = version + 1, updated_sim = ? "
                                     "WHERE task_id = ? AND version = ?", (to_zone, now, t["task_id"], t["version"]))
                if n == 1:
                    self._history(t["task_id"], t["state"], "AVAILABLE", f"zone-agent-{to_zone}", f"CUSTODY_FROM_{from_zone}", now)
                    moved.append(t["task_id"])
        self._flush()
        return moved

    def return_custody(self, original_zone: str, custodian: str, task_ids: Iterable[str], now: float) -> list[str]:
        back = []
        with self.db.tx():
            for tid in task_ids:
                n = self.db.rowcount("UPDATE tasks SET owner_zone = ?, version = version + 1, updated_sim = ? WHERE task_id = ? "
                                     "AND owner_zone = ? AND state = 'AVAILABLE'", (original_zone, now, tid, custodian))
                if n:
                    self._history(tid, "AVAILABLE", "AVAILABLE", f"zone-agent-{original_zone}", "CUSTODY_RETURNED", now)
                    back.append(tid)
        return back

    def report_fact(self, fact) -> dict:
        """Replay a fact queued during an outage. Database wins: a fact that no longer fits is
        recorded as rejected, never forced."""
        from biohive_contracts.enums import FactType
        try:
            if fact.fact_type == FactType.LINE_PICKED:
                rem = self.confirm_line(fact.task_id, fact.worker_id, fact.quantity, fact.sim_time, key=fact.idempotency_key)
                return {"applied": True, "remaining": rem}
            return {"applied": False, "reason": "UNSUPPORTED"}
        except (Rejected, Conflict) as exc:
            return {"applied": False, "reason": str(exc)}
