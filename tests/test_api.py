"""Dashboard API (biohive_api): reads come from the database, actions go in as an operator's would."""
import pytest
from fastapi.testclient import TestClient

from biohive_api import server


@pytest.fixture()
def client():
    server.runner.reset(1, "BIOHIVE")
    server.runner.paused, server.runner.arrivals_per_min = True, 0.0     # tests step time themselves
    with TestClient(server.app, base_url="http://localhost", client=("127.0.0.1", 50000)) as c:      # local mode: this machine
        yield c


def run(c, seconds):
    for _ in range(seconds):
        c.post("/api/control", json={"action": "step"})


def test_layout_has_four_zones_aisles_and_stock(client):
    lay = client.get("/api/layout").json()
    assert [z["zone_id"] for z in lay["zones"]] == ["A", "B", "C", "D"]
    assert any(l["type"] == "AISLE" for l in lay["locations"]) and lay["edges"]
    assert all(p["available"] >= 0 for p in lay["products"])


def test_an_order_from_the_dashboard_is_picked_and_shows_in_the_snapshot(client):
    r = client.post("/api/orders", json={"lines": [{"sku": "SKU-101", "quantity": 2}], "priority": "HIGH"}).json()
    assert r["accepted"] and r["order_id"] == "WEB-0001"
    run(client, 80)
    s = client.get("/api/state").json()
    assert s["system"]["sim_time"] == 80 and len(s["workers"]) == 16 and len(s["zones"]) == 4
    assert {o["order_id"]: o["status"] for o in s["orders"]}["WEB-0001"] == "READY_FOR_DISPATCH"
    task = next(t for t in s["tasks"] if t["order_id"] == "WEB-0001")
    detail = client.get(f"/api/tasks/{task['task_id']}").json()
    assert [h["to_state"] for h in detail["history"]][-1] == "COMPLETED"
    assert client.get("/api/kpis").json()["orders_ready"] == 1


def test_unknown_sku_is_rejected_not_an_error(client):
    r = client.post("/api/orders", json={"lines": [{"sku": "SKU-999", "quantity": 1}]}).json()
    assert r["accepted"] is False and "SKU-999" in r["reason"]


def test_safety_stop_and_clear_from_the_dashboard(client):
    assert client.post("/api/safety/stop", json={"scope": "ZONE", "target": "C", "reason": "SPILL"}).status_code == 200
    run(client, 2)
    assert [s["stop_key"] for s in client.get("/api/state").json()["stops"]] == ["ZONE-C"]
    assert client.post("/api/safety/stop", json={"scope": "AISLE"}).status_code == 422     # needs a target
    client.post("/api/safety/clear", json={"scope": "ZONE", "target": "C"})
    run(client, 2)
    assert client.get("/api/state").json()["stops"] == []


def test_fault_injection_and_validation(client):
    assert client.post("/api/commands", json={"command": "DISCONNECT_ZONE", "params": {"zone": "B"}}).status_code == 200
    run(client, 1)
    assert {z["zone"]: z["alive"] for z in client.get("/api/state").json()["zones"]}["B"] is False
    assert client.post("/api/commands", json={"command": "RESET"}).status_code == 422          # not implemented
    assert client.post("/api/commands", json={"command": "DISCONNECT_ZONE", "params": {}}).status_code == 422
    assert client.post("/api/control", json={"action": "speed", "speed": 3}).status_code == 422


def test_stream_sends_bus_messages(client):
    client.post("/api/orders", json={"lines": [{"sku": "SKU-205", "quantity": 1}]})
    with client.websocket_connect("ws://localhost/api/stream") as ws:
        first = ws.receive_json()                  # what happened before the client connected
        assert first["type"] == "backlog"
        run(client, 3)
        events = {m["event"] for m in first["items"]} | {m["event"] for m in ws.receive_json()["items"]}
    assert "ORDER_ACCEPTED" in events and "WORKER_LOCATION" not in events


def test_reset_starts_a_fresh_run(client):
    client.post("/api/orders/random?n=3")
    run(client, 5)
    sysinfo = client.post("/api/control", json={"action": "reset", "seed": 7, "controller": "B2_OPTIMIZER"}).json()
    assert sysinfo["sim_time"] == 0 and sysinfo["controller"] == "B2_OPTIMIZER" and sysinfo["seed"] == 7
    assert client.get("/api/state").json()["orders"] == []


def sim_commands():
    return [e for e in server.runner.sim.bus.log if e.env.event.value == "SIM_COMMAND"]


def test_bad_command_parameters_are_refused_before_anything_is_published(client):
    before = len(sim_commands())
    for cmd, params in [("BLOCK_AISLE", {"aisle": "Z-99"}), ("SET_MESSAGE_LOSS", {"loss": 5}),
                        ("SET_DELAY", {"delay_s": -1}), ("MAKE_UNAVAILABLE", {"worker_id": "W1", "extra": 1}),
                        ("SHORT_STOCK", {"sku": "SKU-101", "location": "A-01", "missing": 1.5}),
                        ("PARTITION", {"a": "A", "b": "A"})]:
        assert client.post("/api/commands", json={"command": cmd, "params": params}).status_code == 422, cmd
    assert len(sim_commands()) == before


def test_a_safety_stop_lost_on_the_bus_is_reported_not_claimed(client):
    client.post("/api/commands", json={"command": "SET_MESSAGE_LOSS", "params": {"loss": 1}})
    r = client.post("/api/safety/stop", json={"scope": "ZONE", "target": "A"})
    assert r.status_code == 503 and "lost" in r.json()["detail"]
    run(client, 2)
    assert client.get("/api/state").json()["stops"] == []


def test_safety_targets_are_checked_and_all_ignores_a_target(client):
    assert client.post("/api/safety/stop", json={"scope": "ZONE", "target": "Q"}).status_code == 422
    r = client.post("/api/safety/stop", json={"scope": "ALL", "target": "X"}).json()
    assert r["stop_key"] == "ALL-all" and r["status"] == "sent"
    client.post("/api/safety/clear", json={"scope": "ALL"})
    run(client, 2)
    assert client.get("/api/state").json()["stops"] == []


def test_a_stop_sent_while_the_database_is_down_is_pending(client):
    client.post("/api/commands", json={"command": "DATABASE_DOWN"})
    assert client.post("/api/safety/stop", json={"scope": "ZONE", "target": "B"}).json()["status"] == "pending"
    client.post("/api/commands", json={"command": "DATABASE_UP"})
    run(client, 2)
    assert [s["stop_key"] for s in client.get("/api/state").json()["stops"]] == ["ZONE-B"]


def test_cross_origin_actions_are_refused(client):
    r = client.post("/api/orders/random?n=1", headers={"origin": "https://evil.example"})
    assert r.status_code == 403
    assert client.post("/api/orders/random?n=1", headers={"origin": "http://localhost"}).status_code == 200


def test_partition_shows_in_the_snapshot_and_slots_in_the_layout(client):
    client.post("/api/commands", json={"command": "PARTITION", "params": {"a": "C", "b": "A"}})
    assert client.get("/api/state").json()["system"]["partitions"] == ["A-C"]
    client.post("/api/commands", json={"command": "HEAL", "params": {"a": "A", "b": "C"}})
    assert client.get("/api/state").json()["system"]["partitions"] == []
    slots = client.get("/api/layout").json()["slots"]
    assert slots and all(s["location_id"].startswith(s["aisle"]) for s in slots)


def test_stock_per_location_matches_the_per_sku_totals_and_follows_a_pick(client):
    rows = client.get("/api/stock").json()
    assert rows and {"location_id", "type", "zone", "aisle", "sku", "on_hand", "reserved", "available"} <= set(rows[0])
    products = {p["sku"]: p["available"] for p in client.get("/api/layout").json()["products"]}
    for sku, total in products.items():                  # the per-SKU figure is the sum over storage locations
        assert sum(r["available"] for r in rows if r["sku"] == sku and r["type"] not in ("TOTE", "STAGING")) == total

    racks = client.get("/api/stock", params={"zone": "A", "racks_only": True}).json()
    assert racks and all(r["zone"] == "A" and r["type"] == "RACK" and r["aisle"] for r in racks)
    assert all(r["sku"] == "SKU-101" for r in client.get("/api/stock", params={"sku": "SKU-101"}).json())
    assert client.get("/api/stock", params={"sku": "x" * 41}).status_code == 422
    assert all(r["on_hand"] > 0 for r in rows)                  # empty rows only on request

    client.post("/api/orders", json={"lines": [{"sku": "SKU-101", "quantity": 2}], "priority": "HIGH"})
    run(client, 90)
    moved = [r for r in client.get("/api/stock", params={"sku": "SKU-101"}).json() if r["type"] in ("TOTE", "STAGING")]
    assert sum(r["on_hand"] for r in moved) == 2            # picked: off the rack, into a tote, then staging
