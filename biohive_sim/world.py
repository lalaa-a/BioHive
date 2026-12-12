"""The simulated physical warehouse: routing graph, aisle occupancy, blocked edges, hidden shortages.

Agents read the world only through what the simulator lets them "sense" (occupancy of their
own aisles, the route planner). The ledger never reads the world: hidden shortages are found
only when a Resource Agent tries to pick.
"""
from __future__ import annotations

import math
from collections import defaultdict
from typing import Iterable, Optional

import networkx as nx

from biohive_core.db import Db


class World:
    def __init__(self, db: Db):
        self.g = nx.DiGraph()
        for r in db.all("SELECT from_node, to_node, distance_m, narrow, restricted FROM location_edges"):
            if not r["restricted"]:
                self.g.add_edge(r["from_node"], r["to_node"], weight=r["distance_m"], narrow=bool(r["narrow"]))
        self.xy = {r["location_id"]: (r["x"], r["y"]) for r in db.all("SELECT location_id, x, y FROM locations")}
        self.capacity = {r["location_id"]: r["capacity"] for r in db.all(
            "SELECT location_id, capacity FROM locations WHERE type = 'AISLE'")}
        self.zone_of = {r["location_id"]: r["zone_id"] for r in db.all("SELECT location_id, zone_id FROM locations")}
        self.occupants: dict[str, set[str]] = defaultdict(set)   # aisle -> movers inside
        self.slot_cap = {r["node"]: r["capacity"] for r in db.all("SELECT node, capacity FROM movement_slots")}
        self.waiting: dict[str, set[str]] = defaultdict(set)     # slot -> movers waiting at its entrance (08)
        self.heading: dict[str, str] = {}                        # mover -> the slot its route ends in (08)
        self.forced: dict[str, float] = {}                      # aisle -> forced occupancy share (scenario)
        self.blocked: set[str] = set()                          # blocked aisles (safety / scenario)
        self.shortage: dict[tuple[str, str], int] = {}          # (sku, location) -> units missing physically
        self._route_cache: dict = {}

    # ------------------------------------------------------------ sensing
    def occupancy(self, aisle: str) -> float:
        cap = self.capacity.get(aisle) or 1
        return max(self.forced.get(aisle, 0.0), len(self.occupants[aisle]) / cap)

    def slot_wait_s(self, node: str, mover: str, handle_s: float) -> float:
        """Expected wait for a movement slot (08): one handling time for each mover ahead beyond its
        capacity. 0 when the slot has room."""
        cap = self.slot_cap.get(node)
        if not cap:
            return 0.0
        coming = {m for m, n in self.heading.items() if n == node}
        ahead = len((self.occupants[node] | self.waiting[node] | coming) - {mover})
        return max(0, ahead - cap + 1) * handle_s

    def aisles_of(self, zone: str) -> list[str]:
        return sorted(a for a in self.capacity if self.zone_of.get(a) == zone)

    def enter(self, mover: str, node: str) -> None:
        for a in [a for a, s in self.occupants.items() if mover in s]:
            self.occupants[a].discard(mover)
        if node in self.capacity:
            self.occupants[node].add(mover)

    def leave_all(self, mover: str) -> None:
        for s in self.occupants.values():
            s.discard(mover)
        for s in self.waiting.values():
            s.discard(mover)
        self.heading.pop(mover, None)

    # ------------------------------------------------------------ routing (component 08, simplified)
    def route(self, a: str, b: str, congested: Iterable[str] = (), penalty: float = 0.0) -> tuple[list[str], float]:
        """Shortest path avoiding blocked aisles; congested aisles cost distance x (1 + penalty)."""
        if a == b:
            return [a], 0.0
        cong = frozenset(congested)
        key = (a, b, cong, penalty, frozenset(self.blocked))
        if key in self._route_cache:
            return self._route_cache[key]

        def w(u, v, d):
            if (v in self.blocked and v != b) or (u in self.blocked and u != a):
                return None
            return d["weight"] * (1 + penalty if (v in cong or u in cong) else 1)
        try:
            path = nx.shortest_path(self.g, a, b, weight=w)
            dist = sum(self.g[u][v]["weight"] for u, v in zip(path, path[1:]))
        except (nx.NetworkXNoPath, nx.NodeNotFound):
            path, dist = [], math.inf
        self._route_cache[key] = (path, dist)
        return path, dist

    def route_avoiding(self, a: str, b: str, avoid: str) -> list[str]:
        """Shortest path that does not pass through `avoid` (nor blocked aisles), or [] if there is none."""
        if avoid in (a, b):
            return []
        view = nx.restricted_view(self.g, [n for n in {avoid, *self.blocked} if n not in (a, b) and n in self.g], [])
        try:
            return nx.shortest_path(view, a, b, weight="weight")
        except (nx.NetworkXNoPath, nx.NodeNotFound):
            return []

    def distance(self, a: str, b: str) -> float:
        return self.route(a, b)[1]

    def route_cost_s(self, a: str, b: str, speed: float, congested: Iterable[str] = (), penalty: float = 0.0) -> tuple[float, float]:
        """(travel time on the plain route, extra time caused by congestion) in seconds."""
        cong = list(congested)
        plain = self.route(a, b)[1]
        if not cong or penalty <= 0:
            return plain / speed, 0.0
        path, _ = self.route(a, b, cong, penalty)
        if not path:
            return math.inf, 0.0
        weighted = sum(self.g[u][v]["weight"] * (1 + penalty if (v in cong or u in cong) else 1) for u, v in zip(path, path[1:]))
        return plain / speed, max(0.0, weighted - plain) / speed

    def edge_len(self, a: str, b: str) -> float:
        return self.g[a][b]["weight"]

    def position(self, node: str, nxt: Optional[str] = None, progress_m: float = 0.0) -> tuple[float, float]:
        x, y = self.xy[node]
        if nxt is None:
            return x, y
        x2, y2 = self.xy[nxt]
        f = min(1.0, progress_m / self.edge_len(node, nxt))
        return x + (x2 - x) * f, y + (y2 - y) * f

    def invalidate(self) -> None:
        self._route_cache.clear()
