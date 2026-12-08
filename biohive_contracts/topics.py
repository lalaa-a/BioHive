"""Topic tree, QoS, retain and TTL rules (spec v2.0 §12.4, §12.5).

biohive/
  global/{orders,priorities,system_status,arbitration,config}
  zones/<Z>/status          ZONE_STATUS (retained), ZONE_MODE_CHANGED
  zones/<Z>/forecast        FORECAST_UPDATE (retained)
  zones/<Z>/tasks           task events for tasks OWNED by Z (created, status, reserved,
                            accepted, completed, failed, cancelled, lease expired)
  zones/<Z>/advertisements  TASK_ADVERTISEMENT addressed TO Z   (v1: one global topic)
  zones/<Z>/bids            TASK_BID / CONFIRM / DECLINE addressed TO owner Z
  zones/<Z>/signals/<key>   key = aisle, resource id, sku, or congestion|workload (retained per key)
  zones/<Z>/assistance      ASSISTANCE_REQUEST / OFFER, WORKER_LOANED / RETURNED (to Z)
  zones/<Z>/inventory       INVENTORY_ALERT, SHORT_PICK
  resources/<R>/status      WORKER_STATUS / WORKER_OFFLINE (retained per resource)
  resources/<R>/location    WORKER_LOCATION (QoS 0)
  resources/<R>/commands    AWARD, BID_LOST for R
  resources/<R>/progress    TASK_PROGRESS, LEASE_RENEWED, RESOURCE_HEARTBEAT
  movement/{routes,intent,alerts}
  safety/<scope>-<target>   SAFETY_STOP / SAFETY_CLEAR, one retained message per target (e.g. safety/AISLE-C-04,
                            safety/ALL-all); a CLEAR replaces the retained STOP for the same target
  decisions/<agent_id>      DECISION_RECORD (QoS 0)
  agents/<agent_id>/heartbeat
  sim                       SIM_COMMAND

Addressed events (advertisements, bids, awards) need an explicit target:
    route(env, zone="A")          # TASK_ADVERTISEMENT to zone A
    route(env, zone="C")          # TASK_BID / CONFIRM to owner zone C
AWARD / BID_LOST read the resource from payload["worker_id"].
"""
from __future__ import annotations

from typing import Optional

from .enums import Event, ZoneId


def _t(*parts: str) -> str:
    return "/".join(("biohive", *parts))


# ---- fixed topics -------------------------------------------------------
GLOBAL_ORDERS = _t("global", "orders")
GLOBAL_PRIORITIES = _t("global", "priorities")
GLOBAL_SYSTEM_STATUS = _t("global", "system_status")
GLOBAL_ARBITRATION = _t("global", "arbitration")
GLOBAL_CONFIG = _t("global", "config")
MOVEMENT_ROUTES = _t("movement", "routes")
MOVEMENT_INTENT = _t("movement", "intent")
MOVEMENT_ALERTS = _t("movement", "alerts")
SAFETY_ROOT = _t("safety")
SIM = _t("sim")


# ---- keyed topics -------------------------------------------------------
def zone_topic(zone: ZoneId | str, leaf: str) -> str:
    return _t("zones", str(zone), leaf)


def zone_signals(zone: ZoneId | str, key: str) -> str:
    return _t("zones", str(zone), "signals", key)


def resource_topic(worker_id: str, leaf: str) -> str:
    return _t("resources", worker_id, leaf)


def decisions(agent_id: str) -> str:
    return _t("decisions", agent_id)


def safety_key(payload: dict) -> str:
    """Retained key per stop target: <scope>-<target>, or <scope>-all when there is no target.
    Stops for different targets must not replace each other's retained message."""
    return f"{payload.get('scope', 'ALL')}-{payload.get('target') or 'all'}"


def safety(key: str) -> str:
    return _t("safety", key)


def agent_heartbeat(agent_id: str) -> str:
    return _t("agents", agent_id, "heartbeat")


# Wildcard subscriptions
ALL_ZONE_STATUS = _t("zones", "+", "status")
ALL_ZONE_FORECAST = _t("zones", "+", "forecast")
ALL_ZONE_TASKS = _t("zones", "+", "tasks")
ALL_ZONE_SIGNALS = _t("zones", "+", "signals", "+")
ALL_ZONE_ASSISTANCE = _t("zones", "+", "assistance")
ALL_ZONE_INVENTORY = _t("zones", "+", "inventory")
ALL_RESOURCE_STATUS = _t("resources", "+", "status")
ALL_RESOURCE_PROGRESS = _t("resources", "+", "progress")
ALL_RESOURCE_COMMANDS = _t("resources", "+", "commands")
ALL_DECISIONS = _t("decisions", "+")
ALL_HEARTBEATS = _t("agents", "+", "heartbeat")
ALL_SAFETY = _t("safety", "+")
EVERYTHING = _t("#")

SIGNAL_EVENTS = {
    Event.CONGESTION, Event.CONGESTION_CLEARED, Event.WORKLOAD_SPIKE, Event.WORKLOAD_NORMAL,
    Event.LOW_STOCK, Event.EQUIPMENT_FAILURE, Event.AISLE_BLOCKED,
}

# event -> zone leaf. The zone is read from the payload field in _ZONE_FIELD or given explicitly.
_ZONE_LEAF = {
    Event.ZONE_STATUS: "status",
    Event.ZONE_MODE_CHANGED: "status",
    Event.FORECAST_UPDATE: "forecast",
    Event.TASK_CREATED: "tasks",
    Event.TASK_STATUS: "tasks",
    Event.TASK_RESERVED: "tasks",
    Event.TASK_ACCEPTED: "tasks",
    Event.TASK_COMPLETED: "tasks",
    Event.TASK_FAILED: "tasks",
    Event.TASK_CANCELLED: "tasks",
    Event.LEASE_EXPIRED: "tasks",
    Event.TASK_ADVERTISEMENT: "advertisements",
    Event.TASK_BID: "bids",
    Event.CONFIRM: "bids",
    Event.DECLINE: "bids",
    Event.ASSISTANCE_REQUEST: "assistance",
    Event.ASSISTANCE_OFFER: "assistance",
    Event.WORKER_LOANED: "assistance",
    Event.WORKER_RETURNED: "assistance",
    Event.INVENTORY_ALERT: "inventory",
    Event.SHORT_PICK: "inventory",
}
# Payload fields that name the zone a message belongs to, tried in order.
_ZONE_FIELD = ("zone", "owner_zone", "to_zone")
# Events whose zone is an ADDRESS and must be given explicitly (never guessed from payload).
ADDRESSED = {Event.TASK_ADVERTISEMENT, Event.TASK_BID, Event.CONFIRM, Event.DECLINE}

_RESOURCE_LEAF = {
    Event.WORKER_STATUS: "status",
    Event.WORKER_OFFLINE: "status",
    Event.WORKER_LOCATION: "location",
    Event.AWARD: "commands",
    Event.BID_LOST: "commands",
    Event.TASK_PROGRESS: "progress",
    Event.LEASE_RENEWED: "progress",
    Event.RESOURCE_HEARTBEAT: "progress",
}

_FIXED = {
    Event.ORDER_RECEIVED: GLOBAL_ORDERS,
    Event.ORDER_ACCEPTED: GLOBAL_ORDERS,
    Event.ORDER_REJECTED: GLOBAL_ORDERS,
    Event.ORDER_CANCELLED: GLOBAL_ORDERS,
    Event.ORDER_PLAN: GLOBAL_ORDERS,
    Event.RETURN_TO_STOCK_CREATED: GLOBAL_ORDERS,
    Event.FULFILMENT_PROGRESS: GLOBAL_ORDERS,
    Event.FULFILMENT_COMPLETE: GLOBAL_ORDERS,
    Event.INVENTORY_RESERVED: GLOBAL_ORDERS,
    Event.INVENTORY_BOUND: GLOBAL_ORDERS,
    Event.INVENTORY_RELEASED: GLOBAL_ORDERS,
    Event.INVENTORY_PICKED: GLOBAL_ORDERS,
    Event.PRIORITY_UPDATE: GLOBAL_PRIORITIES,
    Event.SYSTEM_STATUS: GLOBAL_SYSTEM_STATUS,
    Event.ESCALATED: GLOBAL_ARBITRATION,
    Event.ARBITRATION_DECISION: GLOBAL_ARBITRATION,
    Event.CONFIG_UPDATED: GLOBAL_CONFIG,
    Event.ROUTE_UPDATE: MOVEMENT_ROUTES,
    Event.MOVEMENT_INTENT: MOVEMENT_INTENT,
    Event.MOVEMENT_ALERT: MOVEMENT_ALERTS,
    Event.DEADLOCK_RESOLVED: MOVEMENT_ALERTS,
    Event.SIM_COMMAND: SIM,
}


SAFETY_EVENTS = {Event.SAFETY_STOP, Event.SAFETY_CLEAR}

_SIGNAL_FAMILY = {"CONGESTION": "congestion", "CONGESTION_CLEARED": "congestion",
                  "WORKLOAD_SPIKE": "workload", "WORKLOAD_NORMAL": "workload"}


def signal_key(payload: dict) -> str:
    """Retained key per signal subject: aisle, resource, sku, or the zone-level family
    (zone-level congestion and workload must not overwrite each other's retained message)."""
    return (payload.get("aisle") or payload.get("resource_id") or payload.get("sku")
            or _SIGNAL_FAMILY.get(str(payload.get("signal")), "zone"))


def topic_for(event: Event | str, payload: Optional[dict] = None, zone: ZoneId | str | None = None) -> str:
    """Return the topic an event must be published on.

    payload  the payload as a dict (keys are read from it)
    zone     target zone for addressed events (advertisements, bids, confirm, decline);
             optional override for other zone events
    """
    event = Event(event)
    payload = payload or {}
    if event in SIGNAL_EVENTS:
        z = zone or payload.get("zone")
        if z is None:
            raise ValueError(f"{event} needs a zone")
        return zone_signals(z, signal_key(payload))
    if event in _ZONE_LEAF:
        if event in ADDRESSED:
            if zone is None:
                raise ValueError(f"{event} is addressed: pass zone=<target zone>")
            z = zone
        else:
            z = zone or next((payload[f] for f in _ZONE_FIELD if payload.get(f)), None)
            if z is None:
                raise ValueError(f"{event} needs a zone (payload has none of {_ZONE_FIELD}): pass zone=")
        return zone_topic(z, _ZONE_LEAF[event])
    if event in _RESOURCE_LEAF:
        wid = payload.get("worker_id")
        if not wid:
            raise ValueError(f"{event} needs payload.worker_id")
        return resource_topic(wid, _RESOURCE_LEAF[event])
    if event in SAFETY_EVENTS:
        return safety(safety_key(payload))
    if event == Event.DECISION_RECORD:
        return decisions(payload.get("agent", "unknown"))
    if event == Event.AGENT_HEARTBEAT:
        return agent_heartbeat(payload.get("agent_id", "unknown"))
    return _FIXED[event]


# ---- QoS (v2: QoS 1 by default; handlers are idempotent and the ledger does CAS) ----
QOS0 = {Event.WORKER_LOCATION, Event.MOVEMENT_INTENT, Event.DECISION_RECORD,
        Event.AGENT_HEARTBEAT, Event.RESOURCE_HEARTBEAT}
DEFAULT_QOS = 1


def qos_for(event: Event | str) -> int:
    return 0 if Event(event) in QOS0 else DEFAULT_QOS


# ---- retained (always with an expiry: MQTT 5 message-expiry-interval = TTL) ----
RETAINED = {
    Event.ZONE_STATUS, Event.FORECAST_UPDATE, Event.WORKER_STATUS, Event.WORKER_OFFLINE,
    Event.SYSTEM_STATUS, Event.CONFIG_UPDATED, Event.SAFETY_STOP, Event.SAFETY_CLEAR,
    *SIGNAL_EVENTS,
}


def retain_for(event: Event | str) -> bool:
    return Event(event) in RETAINED


# ---- default time-to-live in SIM seconds (envelope.expires_at_sim = sim_time + TTL) ----
TTL_S = {
    Event.WORKER_LOCATION: 5,
    Event.MOVEMENT_INTENT: 5,
    Event.RESOURCE_HEARTBEAT: 15,
    Event.AGENT_HEARTBEAT: 15,
    Event.TASK_ADVERTISEMENT: 10,
    Event.TASK_BID: 5,
    Event.AWARD: 10,
    Event.CONFIRM: 10,
    Event.DECLINE: 10,
    Event.WORKER_STATUS: 15,
    Event.ZONE_STATUS: 15,
    Event.FORECAST_UPDATE: 30,
    Event.CONGESTION: 60,
    Event.WORKLOAD_SPIKE: 60,
    Event.AISLE_BLOCKED: 300,
    Event.EQUIPMENT_FAILURE: 300,
    Event.LOW_STOCK: 300,
    Event.SAFETY_STOP: 30 * 86400,     # stays until a SAFETY_CLEAR replaces it; 30 days is only the MQTT 5 cap
    Event.SAFETY_CLEAR: 86400,         # retained so an agent that restarts within a day still sees the clear
    Event.CONFIG_UPDATED: 86400,
    Event.SYSTEM_STATUS: 30,
}
DEFAULT_TTL_S = 30


def ttl_for(event: Event | str) -> float:
    return TTL_S.get(Event(event), DEFAULT_TTL_S)
