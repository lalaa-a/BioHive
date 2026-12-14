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

from biohive_contracts import Config
from biohive_core.db import Db


class World:
    def __init__(self, db: Db, cfg: Optional[Config] = None):
        self.cfg = cfg or Config()
        self.g = nx.DiGraph()
        for r in db.all("SELECT from_node, to_node, distance_m, narrow, restricted FROM location_edges"):
            if not r["restricted"]:
                self.g.add_edge(r["from_node"], r["to_node"], weight=r["distance_m"], narrow=bool(r["narrow"]))
        self.xy = {r["location_id"]: (r["x"], r["y"]) for r in db.all("SELECT location_id, x, y FROM locations")}
        self.capacity = {r["location_id"]: r["capacity"] for r in db.all(
            "SELECT location_id, capacity FROM locations WHERE type = 'AISLE'")}
        self.zone_of = {r["location_id"]: r["zone_id"] for r in db.all("SELECT location_id, zone_id FROM locations")}
        # an aisle is narrow when a narrow edge leads into or out of it; its passing node is where a mover backs off
        self.narrow = {n for u, v, d in self.g.edges(data=True) if d["narrow"] for n in (u, v) if n in self.capacity}
        self.passing = {r["parent_id"]: r["location_id"] for r in db.all(
            "SELECT location_id, parent_id FROM locations WHERE type = 'PASSING'")}
        self.occupants: dict[str, set[str]] = defaultdict(set)   # aisle -> movers inside
        self.forced: dict[str, float] = {}                      # aisle -> forced occupancy share (scenario)
        self.blocked: set[str] = set()                          # blocked aisles (safety / scenario)
        self.shortage: dict[tuple[str, str], int] = {}          # (sku, location) -> units missing physically
        self._route_cache: dict = {}
        from .movement import Traffic                           # the space-time reservation table (08)
        self.traffic = Traffic(self, self.cfg)

    # ------------------------------------------------------------ sensing
    def occupancy(self, aisle: str) -> float:
        cap = self.capacity.get(aisle) or 1
        return max(self.forced.get(aisle, 0.0), len(self.occupants[aisle]) / cap)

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

    # ------------------------------------------------------------ routing (component 08)
    def edge_terms(self, u: str, v: str, cong: Iterable[str] = (), penalty: float = 0.0) -> tuple[float, float, float]:
        """(L, G, K) of one edge in metres: length, congestion cost (length x penalty on a congested aisle) and
        collision risk (length of a narrow edge, where two movers cannot pass)."""
        d = self.g[u][v]["weight"]
        return d, (d * penalty if (v in cong or u in cong) else 0.0), (d if self.g[u][v]["narrow"] else 0.0)

    def path_terms(self, path: list[str], congested: Iterable[str] = (), penalty: float = 0.0) -> tuple[float, float, float]:
        cong = frozenset(congested)
        L = G = K = 0.0
        for u, v in zip(path, path[1:]):
            l, g, k = self.edge_terms(u, v, cong, penalty)
            L, G, K = L + l, G + g, K + k
        return L, G, K

    def path_cost(self, path: list[str], congested: Iterable[str] = (), penalty: float = 0.0) -> float:
        """Cost(R) = alpha L + beta G + gamma K (spec 08), in metres; divide by a speed for seconds."""
        L, G, K = self.path_terms(path, congested, penalty)
        return self.cfg["route_alpha"] * L + self.cfg["route_beta"] * G + self.cfg["route_gamma"] * K

    def route(self, a: str, b: str, congested: Iterable[str] = (), penalty: float = 0.0,
              avoid: Iterable[str] = ()) -> tuple[list[str], float]:
        """Lowest-cost path (alpha L + beta G + gamma K) avoiding blocked aisles and `avoid`; returns its length.
        Restricted and one-way edges are respected because they are not in the graph."""
        if a == b:
            return [a], 0.0
        cong, closed = frozenset(congested), frozenset(self.blocked) | frozenset(avoid)
        key = (a, b, cong, penalty, closed)
        if key in self._route_cache:
            return self._route_cache[key]
        al, be, ga = self.cfg["route_alpha"], self.cfg["route_beta"], self.cfg["route_gamma"]

        def w(u, v, d):
            if (v in closed and v != b) or (u in closed and u != a):
                return None
            l, g, k = self.edge_terms(u, v, cong, penalty)
            return al * l + be * g + ga * k
        try:
            path = nx.shortest_path(self.g, a, b, weight=w)
            dist = sum(self.g[u][v]["weight"] for u, v in zip(path, path[1:]))
        except (nx.NetworkXNoPath, nx.NodeNotFound):
            path, dist = [], math.inf
        self._route_cache[key] = (path, dist)
        return path, dist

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
