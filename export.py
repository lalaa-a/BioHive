"""Generate example messages, JSON Schemas and the event catalogue from the contract.

    python export.py

Writes
  fixtures/<EVENT>.json    one valid envelope per event. Most are HARVESTED from real scenario runs
                           (what the reference agents actually send); the rest are hand-written below.
  schemas/<Model>.json     JSON Schema per payload model, plus Envelope.json
  schemas/events.json      event -> payload model, topic pattern, QoS, retain, TTL
  config/default.json      every config key with default, bounds and tunable flag
For the React dashboard:   npx json-schema-to-typescript schemas/*.json -o dashboard/src/types/
"""
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from biohive_contracts import PARAMS, topics
from biohive_contracts.enums import (
    AgentMode, Capability, Event, InventoryTxnType, Priority, SafetyScope, Severity, SignalType, TaskState, ZoneId,
)
from biohive_contracts.envelope import Envelope, make_envelope
from biohive_contracts.models import (
    PAYLOAD_MODELS, AssistanceOffer, AssistanceRequest, ConfigUpdated, Decline, InventoryAlert, InventoryEvent,
    MovementAlert, MovementIntent, OrderPayload, PriorityUpdate, RouteUpdate, SafetyCommand, Signal, SimCommand,
    TaskCancelled, TaskFailed, WorkerLoan, LeaseEvent, ArbitrationDecision, Escalated, ReturnToStockCreated, ShortPick,
)

HERE = Path(__file__).parent

# event -> (sender, correlation id, payload, address zone for addressed events)
HAND_WRITTEN = {
    Event.ORDER_REJECTED: ("core-services", "ORD-1025", OrderPayload(order_id="ORD-1025", reason="UNKNOWN_SKU: SKU-999"), None),
    Event.ORDER_CANCELLED: ("core-services", "ORD-1024", OrderPayload(order_id="ORD-1024", reason="CUSTOMER_REQUEST"), None),
    Event.PRIORITY_UPDATE: ("global-coordinator", "ORD-1030", PriorityUpdate(order_id="ORD-1030", priority=Priority.URGENT), None),
    Event.DECLINE: ("resource-R1", "TASK-501", Decline(task_id="TASK-501", reservation_id="RSV-000009", worker_id="R1",
                                                       reason="BATTERY_INSUFFICIENT"), "A"),
    Event.TASK_FAILED: ("core-services", "TASK-501", TaskFailed(task_id="TASK-501", owner_zone=ZoneId.A,
                                                                reason="REASSIGN_LIMIT_REACHED", reassign_count=3), None),
    Event.TASK_CANCELLED: ("core-services", "ORD-1024", TaskCancelled(task_id="TASK-503", owner_zone=ZoneId.D,
                                                                      reason="ORDER_CANCELLED"), None),
    Event.LOW_STOCK: ("zone-agent-C", "SIG-C-00010", Signal(signal_id="SIG-C-00010", signal=SignalType.LOW_STOCK, zone=ZoneId.C,
                                                            sku="SKU-205", value=7, activation_threshold=8, activated_sim=120.0,
                                                            ttl_s=300), None),
    Event.EQUIPMENT_FAILURE: ("zone-agent-A", "SIG-A-00011", Signal(signal_id="SIG-A-00011", signal=SignalType.EQUIPMENT_FAILURE,
                                                                    zone=ZoneId.A, resource_id="R1", severity=Severity.CRITICAL,
                                                                    activated_sim=120.0, ttl_s=300), None),
    Event.AISLE_BLOCKED: ("safety-layer", "SIG-C-00012", Signal(signal_id="SIG-C-00012", signal=SignalType.AISLE_BLOCKED,
                                                                zone=ZoneId.C, aisle="C-04", severity=Severity.CRITICAL,
                                                                activated_sim=120.0, ttl_s=300), None),
    Event.WORKLOAD_NORMAL: ("zone-agent-C", "SIG-C-00013", Signal(signal_id="SIG-C-00013", signal=SignalType.WORKLOAD_NORMAL,
                                                                  zone=ZoneId.C, severity=Severity.INFO, value=0.41,
                                                                  clears_signal_id="SIG-C-00001", activated_sim=90.0), None),
    Event.ASSISTANCE_REQUEST: ("zone-agent-C", "REQ-0004", AssistanceRequest(request_id="REQ-0004", zone=ZoneId.C,
                                                                             task_ids=["TASK-501", "TASK-504"], workers_needed=2), None),
    Event.ASSISTANCE_OFFER: ("zone-agent-A", "REQ-0004", AssistanceOffer(request_id=None, from_zone=ZoneId.A, to_zone=ZoneId.C,
                                                                         worker_ids=["W2"], preemptive=True), None),
    Event.WORKER_RETURNED: ("core-services", "TASK-505", WorkerLoan(loan_id="LOAN-00001", worker_id="W2", from_zone=ZoneId.A,
                                                                    to_zone=ZoneId.C, task_id="TASK-505", sim_time=40.0), None),
    Event.ROUTE_UPDATE: ("movement-engine", "TASK-501", RouteUpdate(worker_id="W1", task_id="TASK-501", path=["A-HUB", "C-HUB", "C-02"],
                                                                    distance_m=56.0, time_s=46.7, cost=71.4, congestion_cost=15.4,
                                                                    reason="CONGESTION"), None),
    Event.MOVEMENT_INTENT: ("resource-W1", "W1", MovementIntent(worker_id="W1", from_node="A-HUB", next_nodes=["C-HUB", "C-02"],
                                                                speed_mps=1.2, sim_time=31.0), None),
    Event.MOVEMENT_ALERT: ("movement-engine", None, MovementAlert(alert_id="MVA-0002", node="C-04", worker_ids=["W3", "W9"],
                                                                  kind="YIELD"), None),
    Event.DEADLOCK_RESOLVED: ("movement-engine", None, MovementAlert(alert_id="MVA-0003", node="C-04", worker_ids=["W3", "R3", "W9"],
                                                                     kind="BACKOFF", severity=Severity.INFO), None),
    Event.INVENTORY_RELEASED: ("core-services", "ORD-1024", InventoryEvent(txn_id="TXN-000031", txn_type=InventoryTxnType.RELEASE,
                                                                           sku="SKU-310", location_id="D-01-R02", quantity=3,
                                                                           order_id="ORD-1024", task_id="TASK-503"), None),
    Event.INVENTORY_ALERT: ("core-services", None, InventoryAlert(sku="SKU-205", location_id="C-02-R03", zone=ZoneId.C, available=7,
                                                                  threshold=8, minutes_to_stockout=42.0), None),
    Event.SAFETY_STOP: ("safety-layer", None, SafetyCommand(scope=SafetyScope.AISLE, target="C-04", reason="SENSOR_UNCERTAIN"), None),
    Event.SAFETY_CLEAR: ("safety-layer", None, SafetyCommand(scope=SafetyScope.AISLE, target="C-04", reason="SENSOR_OK"), None),
    Event.CONFIG_UPDATED: ("config-service", None, ConfigUpdated(key="advertise_margin_s", value=15.0, profile="tuned-v1", version=2), None),
    Event.ESCALATED: ("zone-agent-C", "TASK-509", Escalated(agent_id="zone-agent-C", level="L2", subject="TASK-509",
                                                           reason="NO_BIDS_AT_MAX_HOPS", sim_time=12.0), None),
    Event.ARBITRATION_DECISION: ("global-coordinator", "TASK-509", ArbitrationDecision(subject="TASK-509",
                                                                                     ranking=[ZoneId.B, ZoneId.A, ZoneId.D, ZoneId.C],
                                                                                     reason="lowest forecast load first", sim_time=12.0), None),
    Event.RETURN_TO_STOCK_CREATED: ("core-services", "ORD-1024", ReturnToStockCreated(order_id="ORD-1024", task_id="TASK-504",
                                                                                      sku="SKU-101", quantity=2, from_location="STAGING-01",
                                                                                      to_location="A-01-R01"), None),
    Event.SHORT_PICK: ("core-services", "ORD-1024", ShortPick(task_id="TASK-503", zone=ZoneId.D, sku="SKU-310", location_id="D-01-R02",
                                                              expected=3, found=1, rebound_location="C-03-R02", new_task_id="TASK-504"), None),
    Event.LEASE_EXPIRED: ("core-services", "ORD-1024", LeaseEvent(task_id="TASK-501", owner_zone=ZoneId.A, worker_id="R1",
                                                                   reservation_id="RSV-000001", lease_expires_sim=41.0,
                                                                   remaining_qty=2), None),
    Event.SIM_COMMAND: ("dashboard", None, SimCommand(command="FORCE_CONGESTION", params={"aisle": "C-04", "occupancy": 0.9}), None),
}


FIXTURE_EPOCH = datetime(2026, 1, 1, tzinfo=timezone.utc)   # wall clock in fixtures: epoch + sim_time


def harvest() -> dict[Event, Envelope]:
    """Run a few scenarios and keep the first delivered envelope of every event type."""
    from biohive_sim.scenarios import SCENARIOS
    found: dict[Event, Envelope] = {}
    for name in ("happy", "workload-spike", "congestion", "worker-failure", "lease-expiry", "short-pick", "cancellation",
                 "zone-failure"):
        sim = SCENARIOS[name](seed=1)
        for e in sim.bus.log:
            if not e.dropped and e.env.event not in found:
                found[e.env.event] = (e.env, e.topic)
    return found


def main() -> None:
    (HERE / "fixtures").mkdir(exist_ok=True)
    (HERE / "schemas").mkdir(exist_ok=True)
    (HERE / "config").mkdir(exist_ok=True)
    harvested = harvest()
    catalogue, sources = {}, {}
    for event in Event:
        if event in harvested:
            env, topic = harvested[event]
            sources[event.value] = "harvested"
        else:
            sender, corr, payload, zone = HAND_WRITTEN[event]
            env = make_envelope(event, sender, payload, sim_time=120.0, correlation_id=corr)
            topic = topics.topic_for(event, env.payload, zone)
            sources[event.value] = "hand-written"
        # Fixed id and a timestamp derived from sim time: the fixtures change only when the contract, the
        # scenarios or the simulator's behaviour do, so CI can check that they are committed and current.
        # A causation id points at a real message: its id has a random per-process prefix and a counter that
        # moves whenever a scenario sends one message more or less. Neither belongs in a fixture.
        cause = env.causation_id and "MSG-FIXTURE-CAUSE"
        env = env.model_copy(update={"message_id": f"MSG-FIXTURE-{event.value}", "causation_id": cause,
                                     "timestamp": FIXTURE_EPOCH + timedelta(seconds=env.sim_time)})
        Envelope.model_validate_json(env.model_dump_json())
        (HERE / "fixtures" / f"{event.value}.json").write_text(
            json.dumps({"topic": topic, "envelope": json.loads(env.model_dump_json())}, indent=2) + "\n")
        catalogue[event.value] = {"payload_model": PAYLOAD_MODELS[event].__name__, "example_topic": topic,
                                  "addressed": event in topics.ADDRESSED, "qos": topics.qos_for(event),
                                  "retain": topics.retain_for(event), "ttl_s": topics.ttl_for(event),
                                  "fixture": sources[event.value]}
    for model in set(PAYLOAD_MODELS.values()):
        (HERE / "schemas" / f"{model.__name__}.json").write_text(json.dumps(model.model_json_schema(), indent=2) + "\n")
    (HERE / "schemas" / "Envelope.json").write_text(json.dumps(Envelope.model_json_schema(), indent=2) + "\n")
    (HERE / "schemas" / "events.json").write_text(json.dumps(catalogue, indent=2) + "\n")
    (HERE / "config" / "default.json").write_text(json.dumps(
        {k: {"default": p.default, "tunable": p.tunable, "low": p.low, "high": p.high, "note": p.note} for k, p in PARAMS.items()},
        indent=2) + "\n")
    n_h = sum(v == "harvested" for v in sources.values())
    print(f"wrote {len(Event)} fixtures ({n_h} harvested from runs, {len(Event) - n_h} hand-written), "
          f"{len(set(PAYLOAD_MODELS.values())) + 2} schema files, config/default.json")


if __name__ == "__main__":
    main()
