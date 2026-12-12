"""Create and seed the BIO-HIVE demo database (spec v2.0).

    python seed.py [biohive.db] [--with-sample-order] [--layout=star|loops]

Layout (same as v1 so your old IDs still work): 4 zones in a 2x2 grid, 4 aisles per zone
(capacity 10), 3 racks per aisle, one hub per zone, PACK-01 in the centre.
v2 adds: a TOTE location per resource, STAGING-01, QUAR-01, a charger per zone, a passing node
per aisle, narrow-aisle flags, sku classes, and resources per the v2 demo decision
(3 humans + 2 AMRs in zones A and C, 3 humans in B and D: 16 resources).
"""
from __future__ import annotations

import sys
from pathlib import Path

from biohive_contracts.config import Config
from biohive_contracts.enums import ZONE_NEIGHBORS, ZoneId
from biohive_core.db import Db

AISLES_PER_ZONE = 4
RACKS_PER_AISLE = 3
AISLE_CAPACITY = 10
CROSS_AISLE_M = 6.0          # loops layout (config layout = "loops"): far-end link between neighbouring aisles

HUB_XY = {"A": (0, 0), "B": (40, 0), "C": (0, 40), "D": (40, 40)}
PACK_XY = (20, 20)

PRODUCTS = [  # sku, name, weight, class, reorder_min
    ("SKU-101", "Bearing set", 2.0, "STD", 15),
    ("SKU-205", "Hydraulic valve", 3.5, "HEAVY", 8),
    ("SKU-310", "Cable drum", 5.0, "HEAVY", 20),
    ("SKU-120", "Fastener pack", 0.5, "SMALL", 30),
    ("SKU-230", "Safety gloves", 0.3, "SMALL", 25),
    ("SKU-340", "LED panel", 1.8, "STD", 10),
    ("SKU-450", "Control board", 0.4, "SMALL", 12),
    ("SKU-560", "Pallet strap", 0.2, "SMALL", 40),
]

# sku -> location -> on_hand. Every SKU now has stock in two zones so the location choice
# (nearest to the zone with the lowest forecast load) has something to choose between.
INVENTORY = [
    ("SKU-101", "A-01-R01", 50), ("SKU-101", "B-01-R02", 30),
    ("SKU-205", "C-02-R03", 20), ("SKU-205", "D-02-R01", 15),
    ("SKU-310", "D-01-R02", 75), ("SKU-310", "C-03-R02", 40),
    ("SKU-120", "B-02-R01", 120), ("SKU-120", "A-02-R03", 60),
    ("SKU-230", "B-03-R02", 90), ("SKU-230", "C-01-R01", 50),
    ("SKU-340", "C-04-R01", 40), ("SKU-340", "A-03-R01", 25),
    ("SKU-450", "D-03-R03", 60), ("SKU-450", "B-04-R03", 30),
    ("SKU-560", "A-04-R02", 200), ("SKU-560", "D-04-R01", 100),
]

ROBOT_ZONES = ("A", "C")


def resources() -> list[tuple]:
    """(worker_id, type, name, home_zone, capabilities, speed)"""
    out, wid, rid = [], 0, 0
    for z in "ABCD":
        for i in range(3):
            wid += 1
            caps = "PICKING,PACKING" if i == 0 else "PICKING"
            out.append((f"W{wid}", "HUMAN", f"Worker {wid}", z, caps, 1.2))
        if z in ROBOT_ZONES:
            for _ in range(2):
                rid += 1
                out.append((f"R{rid}", "AMR", f"Robot {rid}", z, "ROBOT_PICKING,PICKING", 1.5))
    return out


def build(db_path: str, with_sample_order: bool = False, config: Config | None = None) -> Db:
    if str(db_path) == ":memory:":
        db = Db.sqlite(":memory:")
    else:
        path = Path(db_path)
        if path.exists():
            path.unlink()
        db = Db.sqlite(path)
    db.load_schema()
    seed_db(db, with_sample_order, config)
    return db


def seed_db(db: Db, with_sample_order: bool = False, config: Config | None = None) -> None:
    cfg = config or Config()
    loc = "INSERT INTO locations (location_id, zone_id, type, parent_id, graph_node, x, y, capacity, restricted, passing_node) VALUES (?,?,?,?,?,?,?,?,?,?)"
    edge = "INSERT INTO location_edges (from_node, to_node, distance_m, width_m, narrow, one_way, restricted, allowed_types) VALUES (?,?,?,?,?,?,?,?)"
    with db.tx():
        for z in ZoneId:
            db.execute("INSERT INTO zones VALUES (?,?,?)", (z.value, f"Zone {z.value}", ",".join(str(n) for n in ZONE_NEIGHBORS[z])))
        db.execute(loc, ("PACK-01", "B", "PACKING", None, "PACK-01", *PACK_XY, 0, 0, None))
        db.execute(loc, ("STAGING-01", "B", "STAGING", None, "PACK-01", *PACK_XY, 0, 0, None))
        db.execute(loc, ("QUAR-01", "B", "QUARANTINE", None, "PACK-01", *PACK_XY, 0, 0, None))
        for z, (hx, hy) in HUB_XY.items():
            hub = f"{z}-HUB"
            db.execute(loc, (hub, z, "ZONE_HUB", None, hub, hx, hy, 0, 0, None))
            db.execute(loc, (f"{z}-CHG", z, "CHARGING", hub, hub, hx, hy, 0, 0, None))
            db.execute(edge, (hub, "PACK-01", 28.0, 3.0, 0, 0, 0, "HUMAN,AMR"))
            db.execute(edge, ("PACK-01", hub, 28.0, 3.0, 0, 0, 0, "HUMAN,AMR"))
            for n in range(1, AISLES_PER_ZONE + 1):
                aisle = f"{z}-{n:02d}"
                ax, ay = hx + 6 * n, hy + (5 if z in "AB" else -5)
                narrow = 1 if n == 4 else 0           # the last aisle in each zone is narrow
                db.execute(loc, (aisle, z, "AISLE", hub, aisle, ax, ay, AISLE_CAPACITY, 0, f"{aisle}-P"))
                db.execute(loc, (f"{aisle}-P", z, "PASSING", aisle, aisle, ax, ay, 0, 0, None))
                # movement slot (08): movers pass in a narrow aisle only at its passing node
                db.execute("INSERT INTO movement_slots (node, capacity) VALUES (?, ?)",
                           (aisle, cfg["narrow_slot_movers"] if narrow else AISLE_CAPACITY))
                dist = float(8 + 4 * n)
                loops = cfg["layout"] == "loops"
                # loops layout: aisle 2 is entered from the hub only, aisle 3 is left towards the hub only
                one_in, one_out = loops and n == 2, loops and n == 3
                if not one_out:
                    db.execute(edge, (hub, aisle, dist, 1.2 if narrow else 2.0, narrow, int(one_in), 0, "HUMAN,AMR"))
                if not one_in:
                    db.execute(edge, (aisle, hub, dist, 1.2 if narrow else 2.0, narrow, int(one_out), 0, "HUMAN,AMR"))
                if loops and n < AISLES_PER_ZONE:     # cross-aisle at the far end: aisle n <-> aisle n+1
                    nxt = f"{z}-{n + 1:02d}"
                    db.execute(edge, (aisle, nxt, CROSS_AISLE_M, 2.0, 0, 0, 0, "HUMAN,AMR"))
                    db.execute(edge, (nxt, aisle, CROSS_AISLE_M, 2.0, 0, 0, 0, "HUMAN,AMR"))
                for r in range(1, RACKS_PER_AISLE + 1):
                    db.execute(loc, (f"{aisle}-R{r:02d}", z, "RACK", aisle, aisle, ax, ay + r, 0, 0, None))
        for z, neighbours in ZONE_NEIGHBORS.items():
            for n in neighbours:
                db.execute(edge, (f"{z}-HUB", f"{n}-HUB", 40.0, 3.0, 0, 0, 0, "HUMAN,AMR"))

        for sku, name, w, cls, rmin in PRODUCTS:
            db.execute("INSERT INTO products VALUES (?,?,?,?,?,?)", (sku, name, w, cls, rmin, ""))
        for sku, location, qty in INVENTORY:
            db.execute("INSERT INTO inventory (sku, location_id, on_hand, reserved, version, updated_sim) VALUES (?,?,?,0,1,0)",
                       (sku, location, qty))
            db.execute("INSERT INTO inventory_transactions (txn_id, txn_type, sku, location_id, quantity, actor, sim_time) "
                       "VALUES (?,?,?,?,?,?,?)", (f"TXN-SEED-{sku}-{location}", "RECEIVE", sku, location, qty, "seed", 0.0))

        for wid, rtype, name, z, caps, speed in resources():
            hx, hy = HUB_XY[z]
            db.execute("INSERT INTO workers (worker_id, resource_type, name, home_zone, capabilities, speed_mps) VALUES (?,?,?,?,?,?)",
                       (wid, rtype, name, z, caps, speed))
            db.execute("INSERT INTO worker_status (worker_id, zone_id, status, location_node, load, battery, last_seen_sim) "
                       "VALUES (?,?,?,?,?,?,?)", (wid, z, "AVAILABLE", f"{z}-HUB", 0.0, 0.9 if rtype == "AMR" else None, 0.0))
            db.execute(loc, (f"TOTE-{wid}", z, "TOTE", None, f"{z}-HUB", hx, hy, 0, 0, None))

        for row in cfg.rows():
            db.execute("INSERT INTO config (key, scope, value, profile, version, low_bound, high_bound) VALUES (?,?,?,?,?,?,?)", row)

        db.execute("INSERT INTO agent_status VALUES (?,?,?,?,?)", ("global-coordinator", None, "NORMAL", 0.0, 1.0))
        for z in ZoneId:
            db.execute("INSERT INTO agent_status VALUES (?,?,?,?,?)", (f"zone-agent-{z.value}", z.value, "NORMAL", 0.0, 1.0))

    if with_sample_order:
        from biohive_core.ledger import Ledger
        ledger = Ledger(db, cfg)
        ledger.accept_order("ORD-1024", [("SKU-101", 2), ("SKU-205", 1), ("SKU-310", 3)], "HIGH", now=0.0)
        ledger.plan_order("ORD-1024", now=0.0, zone_rank={"B": 1.0})   # -> zones A, C, D as in the spec example


if __name__ == "__main__":
    args = [a for a in sys.argv[1:] if not a.startswith("--")]
    target = args[0] if args else "biohive.db"
    layout = next((a.split("=", 1)[1] for a in sys.argv if a.startswith("--layout=")), "star")
    build(target, "--with-sample-order" in sys.argv, Config(overrides={"layout": layout})).close()
    print(f"created {target}")
