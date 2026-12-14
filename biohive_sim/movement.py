"""Movement coordination (component 08): the space-time reservation table every mover shares.

Aisles are the capacity-limited places of the layout. A narrow aisle takes `narrow_aisle_capacity` movers
(1: it is reserved as a whole for the passing time, spec 08); a wide aisle takes its capacity. Hubs and the
packing area are open floor and need no reservation.

    holds      the movers committed to an aisle: on the edge into it, inside it, or on the edge out of it.
               A mover takes the hold when it starts the edge into the aisle and gives it back when it
               reaches the next node, so two movers never meet head-on in a narrow aisle.
    bookings   planned slots (node, 1 s slot) along a mover's route for the next reservation_horizon_s:
               cooperative planning, so a mover can wait or take another route BEFORE it reaches a full
               aisle. A booking by a higher-priority mover may overbook a lower one; the lower one is told
               (bumped) and plans again.
    gate       the hard rule. A mover may start an edge into an aisle only if the holds stay within its
               capacity, after imminent bookings and waiters of higher priority (spec 08 yield order:
               URGENT work first, then robots yield to humans, then the lower worker ID goes first).
    waiting    who waits for which aisle; the wait-for graph (mover -> holders of the aisle it waits for)
               finds deadlocks. The lowest-priority mover of a cycle backs off into the passing node of its
               aisle, which frees its hold (spec 08 deadlock detection).

Invariant 5 (spec 17.1): no aisle ever has more holders than its capacity, every mover in or entering an
aisle holds it, and a passing node holds at most one mover. `violations()` checks it every tick.

This table is part of the simulated floor (like aisle occupancy), not shared business state: the Ledger
stays the authority for stock, tasks and workers. In mode B each zone agent would host its zone's part.
"""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Optional

from biohive_contracts import Config

Prio = tuple          # (0 if URGENT else 1, 1 if AMR else 0, worker number): smaller goes first


def mover_priority(worker_id: str, is_amr: bool, urgent: bool) -> Prio:
    digits = "".join(c for c in worker_id if c.isdigit())
    return (0 if urgent else 1, 1 if is_amr else 0, int(digits) if digits else 0, worker_id)


class Traffic:
    def __init__(self, world, cfg: Config):
        self.world, self.cfg = world, cfg
        self.cap_override: dict[str, int] = {}                       # scenarios and tests
        self.holds: dict[str, dict[str, float]] = defaultdict(dict)  # node -> mover -> expected exit (sim s)
        self.bookings: dict[str, dict[str, tuple[float, float, Prio]]] = defaultdict(dict)   # node -> mover -> (start, end, prio)
        self.waiting: dict[str, tuple[str, float, Prio]] = {}         # mover -> (node, since, prio)
        self.pockets: dict[str, str] = {}                             # aisle -> mover in its passing node
        self.at: dict[str, tuple[str, Optional[str], bool]] = {}      # mover -> (node, next node or None, in pocket)
        self.bumped: set[str] = set()                                 # movers whose bookings were overbooked
        self.stats: dict[str, int] = defaultdict(int)
        self.now = 0.0                                                # sim time of the last purge (each tick)

    # ------------------------------------------------------------ capacity
    def capacity(self, node: Optional[str]) -> Optional[int]:
        if node is None or node not in self.world.capacity:
            return None
        if node in self.cap_override:
            return self.cap_override[node]
        if node in self.world.narrow:
            return int(self.cfg["narrow_aisle_capacity"])
        return int(self.world.capacity[node] or 1)

    def holders(self, node: str) -> list[str]:
        return sorted(self.holds.get(node, {}))

    def holds_node(self, mover: str, node: str) -> bool:
        return mover in self.holds.get(node, {})

    # ------------------------------------------------------------ bookings (planned slots)
    def _count(self, node: str, s: int, mover: str, prio: Prio) -> int:
        n = sum(1 for m, until in self.holds.get(node, {}).items() if m != mover and until > s)
        for m, (b0, b1, p) in self.bookings.get(node, {}).items():
            if m != mover and p < prio and b0 < s + 1 and b1 > s:
                n += 1
        return n

    def book(self, mover: str, node: str, start: float, end: float, prio: Prio, now: float) -> Optional[float]:
        """Book node for [start, end), or the earliest later start within the horizon. Returns the booked start,
        or None (nothing booked: the gate decides on arrival). Lower-priority bookings in the way are bumped."""
        cap = self.capacity(node)
        if cap is None:
            return start
        self.bookings[node].pop(mover, None)
        dur = max(1.0, end - start)
        limit = now + self.cfg["reservation_horizon_s"]
        s0 = start
        while s0 <= limit:
            slots = range(int(math.floor(s0)), int(math.ceil(s0 + dur)))
            if all(self._count(node, s, mover, prio) < cap for s in slots):
                self.bookings[node][mover] = (s0, s0 + dur, prio)
                for m, (b0, b1, p) in list(self.bookings[node].items()):
                    if m != mover and p > prio and b0 < s0 + dur and b1 > s0 and m not in self.holds.get(node, {}):
                        if self._count(node, int(math.floor(b0)), m, p) >= cap:
                            del self.bookings[node][m]
                            self.bumped.add(m)
                            self.stats["bumped"] += 1
                return s0
            s0 = math.floor(s0) + 1.0
        return None

    def clear_bookings(self, mover: str) -> None:
        for node in list(self.bookings):
            self.bookings[node].pop(mover, None)

    def booked(self, mover: str, node: str) -> bool:
        return mover in self.bookings.get(node, {})

    # ------------------------------------------------------------ gate (hard rule)
    def can_enter(self, mover: str, node: str, now: float, edge_s: float, prio: Prio) -> tuple[bool, list[str]]:
        cap = self.capacity(node)
        if cap is None or self.holds_node(mover, node):
            return True, []
        holders = self.holders(node)
        ahead = sorted(m for m, (b0, b1, p) in self.bookings.get(node, {}).items()
                       if m != mover and p < prio and b0 <= now + edge_s and b1 > now and m not in self.waiting
                       and m not in holders)
        first = sorted(m for m, (n, _, p) in self.waiting.items() if n == node and m != mover and p < prio)
        ok = len(holders) + len(ahead) + len(first) < cap
        return ok, holders

    def enter(self, mover: str, node: str, until: float) -> None:
        if self.capacity(node) is None:
            return
        self.holds[node][mover] = max(until, self.holds[node].get(mover, until))
        self.bookings.get(node, {}).pop(mover, None)

    def release(self, mover: str, node: Optional[str]) -> None:
        if node is not None and node in self.holds:
            self.holds[node].pop(mover, None)

    def keep_only(self, mover: str, nodes: set[str]) -> None:
        """Give back every slot except those of `nodes` (a mover standing at a node holds only that node)."""
        for node, hs in self.holds.items():
            if node not in nodes:
                hs.pop(mover, None)

    def extend(self, mover: str, now: float) -> None:
        """Holders that stay longer than planned keep their slot (the table follows the floor)."""
        for node, hs in self.holds.items():
            if mover in hs and hs[mover] < now + 1:
                hs[mover] = now + 1

    def release_all(self, mover: str) -> None:
        for hs in self.holds.values():
            hs.pop(mover, None)
        self.clear_bookings(mover)
        self.waiting.pop(mover, None)
        for a in [a for a, m in self.pockets.items() if m == mover]:
            del self.pockets[a]
        self.at.pop(mover, None)
        self.bumped.discard(mover)

    def purge(self, now: float) -> None:
        self.now = now
        for node, bs in self.bookings.items():
            for m in [m for m, (_, b1, _) in bs.items() if b1 < now]:
                del bs[m]

    # ------------------------------------------------------------ waiting, deadlock, back-off
    def wait(self, mover: str, node: str, now: float, prio: Prio) -> float:
        cur = self.waiting.get(mover)
        if cur is None or cur[0] != node:
            self.waiting[mover] = (node, now, prio)
            return now
        return cur[1]

    def stop_waiting(self, mover: str) -> None:
        self.waiting.pop(mover, None)

    def find_cycle(self, mover: str) -> Optional[list[str]]:
        """A cycle through `mover` in the wait-for graph (mover -> holders of the aisle it waits for)."""
        path: list[str] = []
        seen: set[str] = set()

        def dfs(m: str) -> bool:
            if m not in self.waiting:
                return False
            path.append(m)
            seen.add(m)
            for h in self.holders(self.waiting[m][0]):
                if h == mover or (h not in seen and dfs(h)):
                    return True
            path.pop()
            return False
        return list(path) if dfs(mover) else None

    def pocket_free(self, aisle: str) -> bool:
        return aisle in self.world.passing and aisle not in self.pockets

    def to_pocket(self, mover: str, aisle: str) -> None:
        self.pockets[aisle] = mover
        self.release(mover, aisle)
        self.waiting.pop(mover, None)

    def leave_pocket(self, mover: str) -> None:
        for a in [a for a, m in self.pockets.items() if m == mover]:
            del self.pockets[a]

    def in_pocket(self, mover: str) -> bool:
        return mover in self.pockets.values()

    # ------------------------------------------------------------ position and invariant 5
    def report(self, mover: str, node: str, nxt: Optional[str]) -> None:
        self.at[mover] = (node, nxt, self.in_pocket(mover))

    def violations(self) -> list[str]:
        found = []
        for node, hs in sorted(self.holds.items()):
            cap = self.capacity(node)
            if cap is not None and len(hs) > cap:
                found.append(f"{node}: {len(hs)} movers > capacity {cap} ({','.join(sorted(hs))})")
        for mover, (node, nxt, pocket) in sorted(self.at.items()):
            need = [n for n in (nxt, None if pocket else node) if self.capacity(n) is not None]
            if nxt is not None and self.capacity(node) is not None and node not in need:
                need.append(node)                       # leaving an aisle: still in it until the next node
            for n in need:
                if not self.holds_node(mover, n):
                    found.append(f"{mover} in {n} without a reservation")
        return found

    def expected_wait(self, node: str, start: float, dur: float, mover: str = "") -> float:
        """Seconds a mover arriving at `start` for `dur` would wait for a slot, from the holds and bookings in
        the table (spec 07 B: T_congestion from 08 reservations), plus one stay for each mover already waiting
        at the gate without a booking. Beyond the horizon the table knows nothing."""
        cap = self.capacity(node)
        if cap is None:
            return 0.0
        limit = self.now + self.cfg["reservation_horizon_s"]
        queued = sum(1 for m, (n, _, _) in self.waiting.items()
                     if n == node and m != mover and m not in self.bookings.get(node, {}))
        behind = math.ceil(queued / cap) * max(1.0, dur)
        s0 = start
        while s0 <= limit:
            if all(self._count(node, s, mover, (9,)) < cap for s in range(int(math.floor(s0)), int(math.ceil(s0 + max(1.0, dur))))):
                return s0 - start + behind
            s0 = math.floor(s0) + 1.0
        return max(0.0, limit - start) + behind

    def reserved_share(self, node: str, t0: float, t1: float) -> float:
        """Mean booked share of an aisle over [t0, t1): the space-time forecast of congestion (spec 10.1)."""
        cap = self.capacity(node)
        if cap is None or t1 <= t0:
            return 0.0
        slots = range(int(math.floor(t0)), int(math.ceil(t1)))
        used = sum(min(cap, self._count(node, s, "", (9,))) for s in slots)
        return used / (cap * len(slots))
