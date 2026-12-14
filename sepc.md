# BIO-HIVE – System Specification v2.0

**A bio-inspired, multi-agent system for autonomous warehouse operation**

| Field | Value |
| --- | --- |
| Version | 2.0 (supersedes v1.0 of 1 Dec 2026) |
| Date | 5 Dec 2026 |
| Status | Draft for team approval |
| Inputs merged | v1.0 component specification, concept paper (21 Nov 2026), architecture sketch, MQTT topic tree, design review of 5 Dec 2026 |
| Main objective | Build warehouse automation driven by intelligent, cooperating agents that perceive, predict, decide, act and improve, with every decision explainable and every claim measured against centralized baselines |

---

## Contents

1. Purpose, scope and objectives
2. Architecture principles
3. Component map
4. Core warehouse components (01–04)
5. Agent foundation (25–26)
6. BIO-HIVE intelligence components (05–08)
7. Coordination and operational components (09–12)
8. Infrastructure components (13–15)
9. Supporting components (16–24, 27)
10. Cross-cutting intelligence: prediction, learning, autonomy, explainability
11. Automated exception handling
12. Shared contracts
13. Data model and consistency rules
14. Interaction scenarios
15. Configuration defaults
16. Evaluation plan
17. Testing and runtime invariants
18. Technology, build plan and team split
19. Decisions, assumptions and risks
- Appendix A – Source inconsistencies and resolutions
- Appendix B – Changes from v1.0
- Appendix C – Glossary

---

## 1. Purpose, scope and objectives

### 1.1 Purpose

BIO-HIVE is a modular, event-driven multi-agent system for a warehouse. Each zone has its own **Zone Agent**, which makes local decisions. Each worker and robot has a **Resource Agent**, which carries out the work on the floor. A **Global Coordinator** handles only decisions that need a view of the whole warehouse. A message network connects them, and a shared database records stock and task ownership.

The biological ideas give the agents their behaviour:

| Inspiration | Mechanism in BIO-HIVE | Component |
| --- | --- | --- |
| Octopus (distributed nervous system) | Zone Agents decide locally; central brain only coordinates | 05, 09 |
| Quorum sensing / pheromones | Decaying pressure fields, signals with hysteresis and quorum | 06 |
| Honeybee waggle dance / recruitment | Task advertisement, bidding, recruitment of neighbour workers | 07 |
| Social-insect division of labour | Response-threshold self-selection by individual workers | 07, 26 |
| Starling murmuration | Sharing movement intent with the nearest neighbours, smooth flow | 08 |

### 1.2 Scope

In scope for the prototype:

- Order intake, stock reservation, picking, consolidation, packing and dispatch.
- Simulated human workers and autonomous mobile robots (AMRs).
- Decentralized task allocation, congestion handling, routing and collision avoidance.
- Prediction, automatic tuning and limited online learning.
- Failure detection, autonomous operation during outages and recovery.
- A dashboard, a simulator with fault injection, and an evaluation against centralized baselines.

Out of scope: real hardware control, warehouse-to-ERP integration, labour-law scheduling, billing.

### 1.3 Objectives and success criteria

| # | Objective | Measured by | Target for the prototype |
| --- | --- | --- | --- |
| O1 | Automate the full order flow without manual steps | Orders reaching READY_FOR_DISPATCH with no operator action | 100 % in normal scenarios |
| O2 | Decide locally | Autonomy share (decisions at levels L0–L1) | > 90 % |
| O3 | Keep working during failures | Resilience R during coordinator outage | ≥ 95 % |
| O4 | Stay consistent | Runtime invariant violations | 0 across all evaluation runs |
| O5 | Act before overload | Share of offloaded tasks triggered by forecast rather than threshold | Reported; no fixed target |
| O6 | Explain every decision | Decisions with a complete decision record | 100 % |
| O7 | Compare honestly | KPIs vs baselines B1–B3 with 95 % confidence intervals | Report produced; no advantage assumed |

---

## 2. Architecture principles

### 2.1 Layers

1. **Presentation** – React dashboard, fed by REST and WebSocket.
2. **Core services and Ledger** – Orders, Inventory, Workers, Layout, Task Lifecycle; the Ledger API that enforces consistency.
3. **Intelligence** – Zone Agents with signalling, allocation, movement, prediction and learning.
4. **Coordination** – Global Coordinator, Fulfilment, Failure Recovery, Safety Layer.
5. **Execution** – Resource Agents (simulated humans and AMRs) acting in the simulated warehouse.
6. **Infrastructure** – PostgreSQL, message bus (in-memory or MQTT), event log, configuration, security, observability.

### 2.2 Architecture overview

```text
                 ┌──────────── Dashboard (React) ─────────────┐
                 │   REST + WebSocket  (API Gateway, FastAPI)  │
                 └───────────────┬─────────────────────────────┘
      ┌──────────────────────────┼────────────────────────────────┐
      │ Core services + Ledger API (orders, inventory, tasks,      │
      │ workers, layout)  ──  PostgreSQL (single authority)        │
      └──────────▲───────────────▲──────────────────▲─────────────┘
                 │ commands (CAS)│                  │
   ┌─────────────┴───┐   ┌───────┴────────┐   ┌─────┴──────────┐
   │ Zone Agents A–D │◄─►│ Global         │   │ Safety Layer   │
   │ (runtime 25)    │   │ Coordinator    │   │ (veto)         │
   └──────▲──────────┘   └────────────────┘   └──────▲─────────┘
          │      message bus (in-memory or MQTT)       │
   ┌──────┴──────────────────────────────────────────┴───────┐
   │ Resource Agents (26): simulated humans and AMRs          │
   └───────────────────────────▲──────────────────────────────┘
                               │ Simulation Engine (clock, world, faults)
```

### 2.3 Rules every component follows

1. **Local first.** A Zone Agent decides locally unless the task needs a warehouse-wide view.
2. **The Global Coordinator never selects individual workers.** It arbitrates between zones, not between workers.
3. **The bus is transport only.** The database is the authority for inventory and task ownership.
4. **One owner.** Every task has exactly one owner zone and at most one assigned worker, enforced by leases and compare-and-set.
5. **Constraints before scores.** Availability, capability, battery and safety are checked before scoring; safety rules are hard constraints, never weights.
6. **Signals expire.** Every signal has a time and an expiry; stale signals are never acted on.
7. **Hysteresis and dwell time.** Activation and recovery thresholds differ, and a signal stays at least a minimum time, to stop flapping.
8. **Disconnected agents are limited.** They may continue work they already own, but may not create new cross-zone commitments or change shared inventory without a valid reservation.
9. **Idempotency.** Every message and command has a unique ID; duplicates are harmless.
10. **Configuration, not code.** Weights, thresholds and timeouts live in configuration and can be tuned.
11. **Executor reports, owner writes.** The worker doing a task reports progress; only the owner zone (or the lease-expiry job) changes the task state.
12. **Facts are replayed, intents are recomputed.** After an outage, things that physically happened are applied; plans made while disconnected are discarded and decided again.
13. **One clock.** All durations, leases, TTLs and windows are in simulated seconds, read from one `Clock` interface.
14. **Learning stays inside the rules.** Learning may change costs and timing, never safety rules or eligibility.

### 2.4 Run modes

| Mode | Purpose | How it runs |
| --- | --- | --- |
| **A – Deterministic** | Experiments, tuning, ablations, CI tests | All agents in one process, in-memory bus with configurable delay and loss, discrete-event clock, fixed seed. Same seed → same result. |
| **B – Distributed** | Demo, real crash and partition tests | Each agent its own process, Mosquitto MQTT, real-time clock scaled at ≤ 10x. |

The same agent code runs in both modes through the `Bus` and `Clock` interfaces (§5, component 25).

---

## 3. Component map

27 components. Priority: **M** = must have for the two-week prototype, **S** = should have, **C** = could have / later.

| ID | Component | Layer | Bio-inspiration | Authoritative for | Priority | Owner |
| --- | --- | --- | --- | --- | --- | --- |
| 01 | Warehouse Layout Manager | Core | — | Zones, locations, graph, distances | M | M2 |
| 02 | Inventory Management System | Core | — | Stock, reservations, inventory transactions | M | M3 |
| 03 | Order Management System | Core | — | Orders, order lines | M | M3 |
| 04 | Worker and Resource Manager | Core | — | Worker registry, status, capabilities, loans | M | M3 |
| 05 | Autonomous Zone Agent | Intelligence | Octopus | Local zone decisions | M | M1 |
| 06 | Condition Monitoring and Signalling Engine | Intelligence | Quorum sensing, pheromones | Signals and their lifecycle | M | M1 |
| 07 | Cooperative Task Allocation Engine | Intelligence | Honeybee, response thresholds | Bids, scores, batches | M | M1 |
| 08 | Movement and Route Coordination Engine | Intelligence | Starling | Routes, space-time reservations | M | M2 |
| 09 | Global Coordinator | Coordination | Octopus central brain | Global priorities, order plans | M | M3 |
| 10 | Task Lifecycle Manager and Ledger | Coordination | — | Task state, ownership, leases | M | M1 + M3 |
| 11 | Order Consolidation and Fulfilment Manager | Coordination | — | Order-level picking status | M | M3 |
| 12 | Failure Recovery and Resilience Manager | Coordination | — | Incidents, recovery state, custody | S | M4 |
| 13 | Agent Communication Network | Infrastructure | — | Nothing (transport only) | M | M4 |
| 14 | Database and Event History | Infrastructure | — | All persistent records | M | M3 |
| 15 | Dashboard and Monitoring Interface | Infrastructure | — | Nothing (read model and controls) | M | M4 |
| 16 | Safety Layer | Supporting | — | Safety rules, emergency stops | M | M2 |
| 17 | Simulation Engine | Supporting | — | Simulated world, clock, faults | M | M2 |
| 18 | API Gateway and Backend Service | Supporting | — | REST/WebSocket contract | M | M3 |
| 19 | Configuration and Policy Service | Supporting | — | Weights, thresholds, profiles | S | M4 |
| 20 | Security and Access Control | Supporting | — | Identities, roles, topic permissions | S | M4 |
| 21 | Observability and Analytics Service | Supporting | — | KPIs, metrics, invariant monitor | M | M4 |
| 22 | Baseline Controllers (B1, B2, B3) | Supporting | — | Baseline decisions | M | M2 |
| 23 | Packing and Dispatch Manager | Supporting | — | Packing and dispatch status | S (stub) | M3 |
| 24 | Replenishment Manager | Supporting | — | Replenishment tasks | C | M2 |
| 25 | Agent Runtime | Agent foundation | — | Agent loop, beliefs, decision records | M | M1 |
| 26 | Resource Agent (worker / AMR) | Agent foundation | Individual forager | Its own execution state | M | M2 |
| 27 | Learning and Tuning Service | Intelligence | — | Tuned profiles, learned estimators | S | M1 |

---

## 4. Core warehouse components (01–04)

These supply the facts the agents reason about: where things are, what stock exists, what is ordered and who can work.

### 01 – Warehouse Layout Manager

**Purpose:** hold the digital twin of the warehouse as a graph every agent can query.

**Features**

- Create zones and divide them into aisles, racks, shelves and storage locations.
- Give every location a unique ID (for example `A01-R01-S02`) and coordinates.
- Model locations as graph nodes and walkable connections as weighted edges (distance, width, capacity, `narrow` flag).
- Mark restricted areas, one-way aisles, blocked edges, robot-only and human-only edges.
- Mark **passing nodes** in narrow aisles (used for deadlock back-off, §6/08).
- Store pre-computed distances between key locations; refresh on layout change.
- Record neighbouring zones (adjacency list used for advertisements).
- Define special areas: consolidation, packing, dispatch, charging, break, replenishment dock, quarantine, staging.
- Define per-aisle capacity (for example C-04 = 10 units) used for congestion.
- Support several layouts (small test, four-zone demo, 16-zone stress test) with versioning.
- Import from JSON/CSV; export to the simulator and dashboard.
- Validate: no unreachable nodes, no zero-capacity aisles, every location in one zone, every narrow aisle has a passing node or is one-way, every charger reachable.

**Data owned:** zones, locations, location_edges, distances, accessibility flags, capacities.
**Publishes:** LAYOUT_UPDATED. **Consumes:** admin changes only.

### 02 – Inventory Management System

**Purpose:** keep accurate stock by SKU and location, and stop two orders taking the same stock.

**Stock model (corrected in v2.0)**

A pick is a **move** of stock from a storage location to a tote or staging location. Every location, including totes and staging, has its own row.

```text
inventory(sku, location_id, on_hand, reserved, version)
Available(sku, location) = on_hand − reserved
CHECK (on_hand >= 0 AND reserved >= 0 AND reserved <= on_hand)

soft_reserve(order line, q)  : sku_reserved(sku) += q            (on order acceptance)
bind(task, location, q)      : reserved(location) += q            (when the task is planned)
pick(q)                      : reserved(loc) −= q; on_hand(loc) −= q;
                               on_hand(tote) += q                 (one transaction)
dispatch(q)                  : on_hand(staging) −= q
return_to_stock(q)           : on_hand(tote) −= q; on_hand(loc) += q
```

SKU-level availability for order acceptance: `ATP(sku) = Σ on_hand(storage locations) − Σ reserved − sku_soft_reserved`.

**Features**

- Register products with SKU, description, dimensions, weight, handling flags and SKU class (for ETA learning).
- Track stock per location with the model above.
- **Two-step reservation:** soft reservation at SKU level when the order is accepted; hard binding to a location when the task is planned. Re-binding is allowed before the task is RESERVED if a better location appears.
- Location choice rule: nearest to the zone with the lowest forecast load that holds enough stock, then oldest stock first.
- Record every change as an inventory transaction (receive, soft_reserve, bind, release, pick, move, adjust, return, quarantine) with time, actor and idempotency key.
- Track movements between locations (putaway, relocation, replenishment).
- Maintain minimum and reorder thresholds per SKU and location.
- Raise INVENTORY_ALERT on low stock, with **time-to-stock-out** based on the demand forecast.
- Prevent negative stock and double reservation with transactions, row versions and CHECK constraints.
- Short-pick handling: adjust stock, flag location for cycle count, re-bind the remaining quantity (§11).
- Reconcile zone caches with the database after an outage.
- Cycle counts and manual adjustments with audit trail.

**Data owned:** products, inventory, sku_reservations, inventory_transactions, thresholds.
**Publishes:** INVENTORY_RESERVED, INVENTORY_BOUND, INVENTORY_RELEASED, INVENTORY_PICKED, INVENTORY_ALERT, SHORT_PICK. **Consumes:** ORDER_ACCEPTED, ORDER_CANCELLED, TASK_PROGRESS (line confirmations through the Ledger).

Zone Agents keep a read-only cache of their own zone's stock; every reservation and pick goes through the Ledger API.

### 03 – Order Management System

**Purpose:** be the entry point of the workflow: receive orders and turn them into picking work.

**Features**

- Receive orders from the dashboard, REST API or simulator; register order ID, customer reference, priority and due time.
- Validate SKUs and quantities; reject unknown products and invalid quantities.
- Check ATP and soft-reserve stock; support partial acceptance or back-order as a configuration option.
- Look up candidate locations and group lines by zone.
- Hand the order to the Global Coordinator for planning (zones, tasks, priority).
- Priorities LOW, NORMAL, HIGH, URGENT; task priority and deadline derived from them.
- Order states: RECEIVED, VALIDATED, RESERVED, PLANNED, PICKING, PARTIALLY_PICKED, CONSOLIDATING, PACKING, READY_FOR_DISPATCH, DISPATCHED, CANCELLED, FAILED.
- Cancellation at any stage: open tasks are cancelled; lines already picked generate RETURN_TO_STOCK tasks.
- Order changes (quantity down, line removed) handled as partial cancellation.
- Timestamps for arrival, validation, first pick, ready, dispatch.
- Idempotent creation: a duplicate order ID is rejected, not duplicated.

**Data owned:** orders, order_items, order status history.
**Publishes:** ORDER_RECEIVED, ORDER_ACCEPTED, ORDER_REJECTED, ORDER_CANCELLED, RETURN_TO_STOCK_CREATED. **Consumes:** FULFILMENT_PROGRESS, FULFILMENT_COMPLETE.

Example: ORD-1024 (HIGH) with SKU-101 × 2 (A01-R01), SKU-205 × 1 (C02-R03), SKU-310 × 3 (D01-R02) becomes three picking tasks for zones A, C and D.

### 04 – Worker and Resource Manager

**Purpose:** keep the registry and live status of every human worker and AMR. It does not assign work.

**Features**

- Register workers and robots with unique IDs, resource type, home zone and allowed zones.
- Capabilities and certifications: PICKING, PACKING, FORKLIFT, HEAVY_LIFT, COLD_STORAGE, ROBOT_PICKING.
- Latest position only in the live table; sampled history in `movements`.
- **Worker load** = `(remaining effort of queued and active tasks, s) / horizon_s` (horizon 300 s), capped at 1.
- Shifts, scheduled breaks, break compliance.
- Task history and learned handling time per worker × SKU class (shared with 27).
- Status: AVAILABLE, ASSIGNED, IN_PROGRESS, PAUSED, BREAK, CHARGING, OFFLINE, UNAVAILABLE.
- OFFLINE after 3 missed heartbeats (heartbeat every 5 s).
- Robot state: battery %, charging, payload, speed, energy use per metre, fault codes.
- **Worker loans** between zones (§12.9): at most one active loan per worker.
- **Bid holds:** at most `max_open_bids_per_worker` (default 1) open bid holds per worker.
- Version column on `worker_status` for compare-and-set.
- Status queries for Zone Agents: eligible workers by zone, capability, battery and availability.

| Status | Meaning | May receive a task? |
| --- | --- | --- |
| AVAILABLE | Ready | Yes |
| ASSIGNED | Task accepted, not started | Only a compatible task if load allows (batching) |
| IN_PROGRESS | Performing a task | Only appended to its current batch if on route |
| PAUSED | Temporarily unavailable | No |
| BREAK | Scheduled break | No |
| CHARGING | Robot charging | Only if battery ≥ `battery_min_for_task` and task urgent |
| OFFLINE | Not communicating | No; tasks reclaimed when their lease expires |
| UNAVAILABLE | Cannot work | No |

**Data owned:** workers, worker_status, worker_capabilities, shifts, worker_loans, bid_holds.
**Publishes:** WORKER_STATUS (retained), WORKER_OFFLINE, WORKER_REGISTERED, WORKER_LOANED, WORKER_RETURNED. **Consumes:** TASK_ACCEPTED, TASK_COMPLETED, TASK_PROGRESS, resource heartbeats and locations.

---

## 5. Agent foundation (25–26)

### 25 – Agent Runtime

**Purpose:** one small framework that every agent runs on, so behaviour, logging, testing and learning are the same everywhere.

**Agent loop (every decision tick, default 1 s sim):**

```text
perceive   → update beliefs from messages (drop expired, dedupe by message_id)
predict    → short-horizon forecasts (load in 60/300 s, ETAs, congestion)
deliberate → generate options; remove options that break hard constraints; score
commit     → act through the Ledger API (CAS); publish messages
record     → decision record: inputs, options, costs, removed options, choice, reason
learn      → update estimators from outcomes (ETA error, bid win rate)
```

**Features**

- **Belief store:** each belief has a value, timestamp, source and confidence. Confidence falls with age. Low-confidence beliefs about safety-relevant facts default to the safe value (for example "aisle congested", "worker unavailable").
- **Interfaces:** `Clock` (simulated or real), `Bus` (in-memory or MQTT), `Ledger` (command API), `Config` (live, versioned), `DecisionLog`.
- **Inbox:** deduplication by `message_id`, expiry check, priority for safety messages.
- **Back-pressure:** if the inbox grows past `inbox_high_water`, the agent processes safety and ownership messages first and drops telemetry.
- **Heartbeat** and last-will registration.
- **Snapshot** of beliefs and local queues for recovery.
- **Mode handling:** NORMAL, AUTONOMOUS (coordinator or bus unreachable), DEGRADED (ledger unreachable: execute owned work and queue facts only), CUSTODY (temporarily holding a failed neighbour's AVAILABLE tasks).
- **Test hooks:** step one tick at a time; inject beliefs; read decision records.

**Skeleton (Python, asyncio):**

```python
class Agent(ABC):
    def __init__(self, agent_id, clock, bus, ledger, config, log):
        self.id, self.clock, self.bus, self.ledger = agent_id, clock, bus, ledger
        self.cfg, self.log = config, log
        self.beliefs = BeliefStore(clock)          # value + timestamp + confidence
        self.inbox = DedupQueue(ttl_s=60)
        self.mode = Mode.NORMAL

    async def run(self):
        while not self.stopped:
            self.perceive(self.inbox.drain())
            forecast = self.predict()
            options = self.generate_options(forecast)
            feasible = [o for o in options if self.constraints_ok(o)]  # hard rules first
            chosen = self.select(feasible)                              # lowest cost
            for action in chosen:
                await self.commit(action)                               # CAS via ledger
            self.log.decision(self.id, self.clock.now(), options, feasible, chosen)
            self.learn()
            await self.clock.sleep(self.cfg.tick_s)
```

### 26 – Resource Agent (worker / AMR)

**Purpose:** give every human worker and robot its own agent that executes work, protects itself and reports. This is the "individual forager" in the honeybee analogy.

**Features**

- Receive AWARD messages; confirm or decline within the lease (robots: automatic within rules; simulated humans: configurable delay and acceptance probability).
- Execute a batch: follow the route, wait at reservations, pick, confirm each line through the Ledger, report TASK_PROGRESS.
- **Lease renewal** every `lease_renew_s` while ACCEPTED or IN_PROGRESS.
- Obey SAFETY_STOP immediately; keep minimum separation; yield by the rules in §6/08.
- **Battery management (AMR):** refuse tasks whose energy need (task + return to charger + 10 % reserve) exceeds battery; opportunity-charge when idle and battery < `battery_opportunity_charge`; hand off a task at the nearest node if energy becomes insufficient.
- Report capability changes and fault codes.
- **Response-threshold self-selection** for low-priority work types (§6/07 E).
- Learn its own handling time per SKU class; share with 27.
- Heartbeat and position (QoS 0).

**May not:** change task ownership, change inventory except confirming its own bound lines, accept work from a zone that does not own it or has not loaned it.

**Publishes:** RESOURCE_HEARTBEAT, TASK_PROGRESS, CONFIRM / DECLINE, LEASE_RENEWED, location updates. **Consumes:** AWARD, BID_LOST, SAFETY_STOP / SAFETY_CLEAR, ROUTE_UPDATE, commands on `resources/{id}/commands`.

---

## 6. BIO-HIVE intelligence components (05–08)

These components implement the biological ideas and are what separate BIO-HIVE from a conventional warehouse management system. Each Zone Agent hosts instances of 06, 07 and 08 for its zone.

### 05 – Autonomous Zone Agent (octopus-inspired)

**Purpose:** give each zone its own intelligence. One Zone Agent per zone, each its own process in distributed mode, built on the Agent Runtime (25).

**Local state (beliefs)**

Zone ID; read-only inventory cache; local Resource Agents with position, load, battery and status; active, pending and batched tasks; zone load and its forecast; aisle pressure fields; neighbour list with their last forecasts; open advertisements and bids; worker loans in and out; active signals; current mode.

**Zone load (defined)**

```text
zone_load = (queued_effort_s + in_progress_remaining_s) / (available_workers × horizon_s)
horizon_s = 300
```

**Features**

- **Local task management:** receive tasks from the Global Coordinator; bind locations; batch; assign through the allocation engine (07); track execution through TASK_PROGRESS; handle lease expiry and reassignment.
- **Forecast-driven decisions:** advertise a task when its predicted local finish is later than its deadline minus a margin (07 C), not only when load crosses a threshold.
- **Cooperation:** publish ZONE_STATUS and FORECAST_UPDATE; advertise to neighbours; bid with held workers; accept loans; offer **pre-emptive loans** of idle workers to neighbours whose forecast load is high.
- **Local reactions:** reduce assignments into congested aisles; re-plan when a resource becomes unavailable; give urgent work priority; allow pre-emption only of work that has not started.
- **Autonomous mode:** when the coordinator or bus is unreachable, keep executing owned work, queue cross-zone actions as intents, queue completed picks as facts, and synchronize on recovery (facts replayed, intents recomputed).
- **Custody:** if a neighbour zone agent is offline for more than `custody_timeout_s`, temporarily take its AVAILABLE tasks (never its in-progress ones) and return them on recovery.
- **Escalation:** raise ESCALATED (level and reason) when the autonomy ladder (§10.3) requires it.
- **Self-protection:** refuse tasks that would push zone load above `zone_load_max` or break safety rules; back off under inbox pressure.
- **Explainability:** every decision produces a DECISION_RECORD.

**Decision thresholds (defaults, tunable)**

| Parameter | Default | Effect |
| --- | --- | --- |
| Decision tick | 1 s | One sense–decide–act cycle |
| Workload spike / recover | 0.80 / 0.65 | WORKLOAD_SPIKE on / off |
| Pending-task spike | 10 tasks | Consider advertising lowest-priority tasks |
| Advertise margin | 30 s | Advertise if predicted finish > deadline − margin |
| Max advertisements per tick | 5 | Prevents storms |
| Heartbeat | 5 s; offline after 3 missed | |
| Custody timeout | 30 s | Neighbour takes AVAILABLE tasks of a failed zone |

**Worked example:** Zone C receives 15 picking tasks quickly. Its forecast shows 6 of them will finish late. It advertises the 5 lowest-priority late tasks to zones A and D. Zone A holds worker W1 and bids; Zone C scores the bid with its own cost formula, reserves, receives W1's confirmation and stays owner. The Global Coordinator sees the change in ZONE_STATUS but makes no choice.

**Class interface:** `perceive`, `predict`, `monitor_conditions`, `process_signals`, `plan_batches`, `assign_local_tasks`, `advertise_tasks`, `evaluate_bids`, `bid_on_advertisement`, `offer_loan`, `coordinate_movement`, `handle_worker_unavailable`, `take_custody`, `sync_after_recovery`, `record_decision`.

### 06 – Condition Monitoring and Signalling Engine (quorum-sensing-inspired)

**Purpose:** let agents detect conditions and tell the right neighbours, without central polling.

**A. Pressure fields**

Each zone keeps a field φ per aisle and one per zone. Evidence adds to the field; time removes it:

```text
φ(t + Δ) = φ(t) · e^(−kΔ) + Σ deposits        k = field_decay_k
```

Deposits: a mover entering the aisle (weighted by occupancy share), a pick delayed by congestion, a task waiting longer than target, a near-conflict reported by movement. The occupancy measure from v1.0 stays as the main deposit:

```text
O = occupied capacity / total capacity × 100
```

For C-04 with capacity 10 and 9 units inside, O = 90 %.

**B. Signal rules**

- Activation and recovery levels with hysteresis (congestion: activate at 0.85, clear at 0.60).
- Minimum dwell time (`min_signal_dwell_s`) before a signal may clear.
- Severity INFO, WARNING, CRITICAL.
- **Quorum:** zone-level CRITICAL only when at least `quorum_sources` independent sources agree (two aisles, or one aisle plus a load signal). Independent = different sensors or different agents.
- Every signal has `activated_at` and a TTL; expired signals are removed and never acted on.
- Deduplication: an unchanged active signal is republished at most once per `signal_refresh_s`.
- CONGESTION_CLEARED (or RECOVERY for other types) when the condition returns to normal.
- Sent only to relevant neighbours (topic per zone).

**C. Receiving side**

Each receiver computes **relevance** = share of its planned routes or tasks that touch the signalled area. Relevance 0 → ignored (and recorded). Otherwise it adjusts route costs, scores or advertising.

| Signal | Trigger | Possible response |
| --- | --- | --- |
| CONGESTION | Aisle field ≥ 0.85 | Raise edge cost, reroute, delay non-urgent moves |
| CONGESTION_CLEARED | Field ≤ 0.60 after dwell | Resume normal routing |
| WORKLOAD_SPIKE | Zone load ≥ 0.80 or pending ≥ 10 | Advertise, request loans |
| WORKLOAD_NORMAL | Zone load ≤ 0.65 | Stop advertising, offer loans |
| LOW_STOCK | Below reorder threshold or time-to-stock-out < limit | Replenishment task |
| EQUIPMENT_FAILURE | Resource or equipment unavailable | Reassign, mark unavailable |
| ASSISTANCE_REQUEST | Zone needs capacity | Neighbours evaluate, bid or loan |
| AISLE_BLOCKED | Safety or simulator block | Close edge, re-plan all routes |

### 07 – Cooperative Task Allocation Engine (honeybee-inspired)

**Purpose:** decide who does each task. It works at three levels: **worker level** (which worker inside a zone), **zone level** (which zone helps) and **self-selection** (idle workers claiming low-priority work).

**A. Allocation steps (worker level)**

1. Bind the task to a storage location (02).
2. Add the task to a batch if a compatible batch exists (E).
3. Retrieve eligible Resource Agents: available, capable, allowed in the zone, enough battery, not on an incompatible task, no conflicting bid hold.
4. For each candidate compute travel time with the route planner (not straight-line), queue time, congestion delay and handling time.
5. Compute the cost (B).
6. Choose the lowest cost; ties break by lower load, then lower worker ID.
7. Reserve through the Ledger (CAS) and send AWARD.
8. On CONFIRM, move the task to ACCEPTED.

**B. Cost in seconds**

All costs are in seconds, so bids from different zones are directly comparable and easy to explain.

```text
Cost_i = T_travel,i + T_queue,i + T_congestion,i + T_handle,i
       + λ_late · max(0, finish_i − deadline)
       + λ_load · (load_i)² · T_ref
       + λ_cap  · (1 − capability_match_i) · T_ref
       + λ_batt · battery_penalty_i                    (AMRs only)
```

| Term | Meaning | Source |
| --- | --- | --- |
| T_travel | Route time to the first pick | 08 route planner |
| T_queue | Time until the worker is free | Resource queue |
| T_congestion | Expected extra delay on congested edges | 06 fields, 08 reservations |
| T_handle | Learned handling time for this SKU class and worker | 27 estimators |
| finish_i | Now + all terms above | — |
| load_i | Worker load 0–1 | 04 |
| capability_match | 1 = full skill match, lower for partial or slower skills | 04 history |
| battery_penalty | Seconds needed to recharge if the task drains below the opportunity level | 26 |
| T_ref | Converts unitless terms to seconds (default 60) | 19 |

The squared load term spreads work instead of filling the nearest worker first. v1.0 weights map as w_d → travel, w_w → λ_load, w_c → congestion, w_p → λ_cap.

Example (task at C-04, deadline 120 s from now, T_ref 60, λ_load 1):

| Worker | Travel | Queue | Congestion | Handle | Load | Cost (s) | Note |
| --- | --- | --- | --- | --- | --- | --- | --- |
| W1 | 45 | 0 | 0 | 20 | 0.20 | 67.4 | Far but free |
| W2 | 15 | 60 | 0 | 20 | 0.85 | 138.4 | Overloaded |
| W3 | 8 | 10 | 40 | 20 | 0.40 | 87.6 | Nearest, route through C-04 |
| W4 | 30 | 0 | 0 | 20 | 0.10 | **50.6** | Chosen |

**C. Zone-level cooperation: advertisement and contract net**

*When to advertise* (any of):

- predicted local finish > deadline − `advertise_margin_s`, and expected gain from neighbours (learned bid history) > advertising cost;
- WORKLOAD_SPIKE is active;
- a required capability is missing locally.

*Advertisement fields:* task ID or batch ID, origin zone, type, location, priority, estimated duration, required capabilities, deadline, bid window, hops, radius.

*Protocol:*

```text
Owner zone                     Bidder zone                    Resource agent
ADVERTISE (window W) ───────►  check eligibility, place hold ►  hold (1 open bid max)
          ◄──────────────────  BID (raw cost components, hold_until)
at W end: score all bids with owner's formula
CAS task → RESERVED ────────►  AWARD (lease L) ─────────────►  CONFIRM / DECLINE
          ◄──────────────────  CONFIRMED
CAS RESERVED → ACCEPTED; loan recorded
BID_LOST to other bidders ──►  release holds
```

- Bids carry raw components `{t_travel, t_queue, t_cong, t_handle, load, cap_match, battery}`; the owner recomputes the cost with its own configuration.
- Holds are released automatically at `hold_until` (window + 1 s).
- On DECLINE or lease expiry, the owner takes the next-best bid without re-advertising.
- No bids → AVAILABLE with hops + 1 and a wider radius; at `max_hops` → escalate to level L2 (§10.3).
- Loop prevention: never re-advertise back to the origin zone; record bid history.

**D. Reservation rules**

- One reservation per task, enforced by compare-and-set on the task row (§12.8).
- One active task per worker, enforced by compare-and-set on `worker_status`.
- Leases: RESERVED 10 s; ACCEPTED and IN_PROGRESS 30 s, renewed every 10 s by the Resource Agent.

**E. Response-threshold self-selection (division of labour)**

For low-priority, non-urgent work (replenishment, re-slotting, cycle counts), idle Resource Agents may claim tasks themselves through the Ledger. The probability that worker *i* engages with task type *j*:

```text
P_ij = s_j^n / (s_j^n + θ_ij^n)          n = 2
```

- `s_j` (stimulus) grows with how long tasks of type *j* have waited.
- `θ_ij` (threshold) decreases by `θ_learn` each time *i* does type *j* (specialization) and increases slowly by `θ_forget` otherwise, within `[θ_min, θ_max]`.

**F. Batching and pick sequence**

- Group compatible tasks into batches limited by tote capacity, deadline spread (`batch_max_deadline_spread_s`) and priority.
- Sequence picks with nearest neighbour then 2-opt on the layout graph.
- The allocation unit is the batch; the cost uses the batch route time.

**G. Dynamic reallocation**

A task returns to allocation when a worker becomes unavailable, a route becomes unsafe, the lease expires, or a much better candidate appears for an URGENT task that has not started. At most `reassign_limit` (3) reallocations per task.

**H. Fairness**

Record bid history and win rates per zone; the dashboard shows whether a zone is always helping or always being helped.

**Publishes:** TASK_ADVERTISEMENT, TASK_BID, AWARD, BID_LOST, TASK_RESERVED. **Consumes:** TASK_CREATED, signals, FORECAST_UPDATE, CONFIRM / DECLINE.

### 08 – Movement and Route Coordination Engine (starling-inspired)

**Purpose:** move workers and robots safely and efficiently. Starlings inspire the local sharing of intent; routing uses standard graph algorithms.

**Features**

- **Route planning:** NetworkX graph; edge weight = distance × (1 + congestion penalty); Dijkstra or A*; restricted areas and one-way edges respected; alternative routes on request.
- **Space-time reservations (cooperative A\*):** each mover reserves (node, time slot) along its path for the next `reservation_horizon_s`. Narrow aisles are reserved as a whole for the passing time.
- **Topological neighbours:** each mover shares intent (position, next hops, speed) with its nearest k = 6–7 movers and adjusts speed for smooth flow in wide aisles.
- **Congestion-aware movement:** active CONGESTION raises edge cost; non-urgent moves into congested aisles are delayed.
- **Collision avoidance and yielding:** urgent task first, then robots yield to humans, then lower worker ID.
- **Deadlock detection:** each tick, build a wait-for graph; a cycle triggers resolution — the lowest-priority mover in the cycle backs off to the nearest passing node and re-plans.
- **Liveness under uncertainty:** a mover stopped by uncertain data requests fresh data after 3 s and escalates to its zone after 10 s; the zone may close the edge and re-plan through other routes.
- **Re-planning:** only when route cost changes by more than 15 %, a reservation conflict appears, or a blocking signal arrives.
- **Route ETAs** for the allocation engine.

```text
Cost(R) = α · L(R) + β · G(R) + γ · K(R)
```

L = route time, G = congestion cost, K = collision and safety risk. Routes that break safety rules are infeasible whatever their cost.

**Prototype:** NetworkX graph, A*, reservation table keyed by (node, slot), 1 s movement tick.

**Publishes:** ROUTE_UPDATE, MOVEMENT_INTENT, MOVEMENT_ALERT, DEADLOCK_RESOLVED. **Consumes:** CONGESTION signals, AISLE_BLOCKED, TASK_ACCEPTED, SAFETY_STOP / SAFETY_CLEAR.

---

## 7. Coordination and operational components (09–12)

### 09 – Global Coordinator

**Purpose:** coordinate warehouse-wide matters without controlling local decisions.

**Features**

- Receive accepted orders; create the order plan (zones, tasks, priorities, deadlines); create tasks through the Ledger.
- Send tasks to Zone Agents; each zone decides how to execute.
- Maintain global priorities; re-rank when an URGENT order arrives (PRIORITY_UPDATE).
- Coordinate multi-zone orders (dependencies, consolidation timing).
- Keep a high-level view of zones from ZONE_STATUS and FORECAST_UPDATE (sent at 1 Hz and on significant change), not by polling.
- **Arbitrate** (level L2) when zone negotiation fails or two zones compete for scarce help: decide which zone's request has priority (by order priority, then deadline, then arrival). The winning zone still chooses the worker.
- Re-plan orders under global constraints (level L3): dock limits, total workers on shift, restricted-zone rules.
- Monitor zone agent heartbeats; mark zones DEGRADED or OFFLINE.
- Publish SYSTEM_STATUS.
- After its own restart, rebuild state from the database (it holds no unique state).

**Must not:** pick workers, hold the only copy of any state, or be required for local picking to continue.

**Publishes:** ORDER_PLAN, TASK_CREATED, PRIORITY_UPDATE, SYSTEM_STATUS, ARBITRATION_DECISION. **Consumes:** ORDER_ACCEPTED, ZONE_STATUS, FORECAST_UPDATE, ESCALATED, TASK_STATUS.

### 10 – Task Lifecycle Manager and Ledger

**Purpose:** be the single source of truth for task state and ownership, and offer the Ledger API that all agents use to change shared state.

**Features**

- Generate unique task IDs (for example TASK-501) with type, location, quantity, priority, deadline, order link, batch link and required capabilities.
- Enforce the task state machine v2 (§12.7); illegal transitions are rejected.
- Record owner zone, assigned worker, reservation ID, lease expiry, reassign count, remaining quantity.
- Track dependencies (pack after all picks; replenish before pick).
- Prevent duplicate execution with compare-and-set on version.
- **Lease-expiry job:** every tick, expire leases and return tasks to AVAILABLE with the remaining quantity.
- Complete task history (every transition with actor, time, reason, causation ID).
- Detect stuck tasks (no transition within the state timeout) and notify Failure Recovery.
- Expose the **Ledger API** (§12.8). The Ledger enforces consistency only; it makes no allocation decision.

**Publishes:** TASK_CREATED, TASK_STATUS, TASK_RESERVED, TASK_ACCEPTED, TASK_COMPLETED, TASK_FAILED, LEASE_EXPIRED. **Consumes:** Ledger commands.

### 11 – Order Consolidation and Fulfilment Manager

**Purpose:** make sure the whole order is ready; one zone finishing never counts as the order finished.

**Features**

- Track which lines have reached consolidation, by zone.
- Order-level status (for example 2 of 3 zones done); report FULFILMENT_PROGRESS.
- Detect missing, short-picked or damaged items; request re-pick through the Coordinator.
- Verify quantities against order lines.
- Release to packing only when every picking task is COMPLETED and verified.
- Mark READY_FOR_DISPATCH with timestamps.
- Report late or incomplete orders with the reason (from decision records).

### 12 – Failure Recovery and Resilience Manager

**Purpose:** keep operations reliable when agents, workers or communications fail.

**Features**

- Detect offline Zone Agents, silent Resource Agents, communication timeouts and unacknowledged messages.
- Coordinate lease-based reclaim of abandoned tasks (with 10).
- Trigger **custody**: assign a failed zone's AVAILABLE tasks to a neighbour after `custody_timeout_s`; return them on recovery.
- Run recovery synchronization: send authoritative state; the agent replays queued **facts** (picks done) through the Ledger and discards queued **intents**; database wins on any conflict.
- Prevent conflicting inventory updates and duplicate ownership during and after failures.
- Incident log (detected, impact, action, resolved) shown on the dashboard.
- Health score per agent; recommend or trigger restart in the simulator.
- Degraded modes:

| Failure | Mode | Allowed | Not allowed |
| --- | --- | --- | --- |
| Global Coordinator down | Zones AUTONOMOUS | Owned work, local allocation, neighbour bidding | New order plans, L2/L3 arbitration |
| Bus down / partition | Zones AUTONOMOUS (isolated) | Owned work; facts queued | Cross-zone bids and loans |
| Ledger / database down | Zones DEGRADED | Continue IN_PROGRESS picks; queue facts | New reservations, new tasks |
| Zone agent down | Neighbour CUSTODY | AVAILABLE tasks moved after timeout | Touching its in-progress tasks |
| Resource agent silent | Lease expiry | Task returns with remaining qty | — |

---

## 8. Infrastructure components (13–15)

### 13 – Agent Communication Network

**Purpose:** reliable publish-subscribe between agents and services. In distributed mode, MQTT 5 with Mosquitto; in deterministic mode, an in-memory bus with the same interface and configurable delay and loss. The bus is transport only.

**Features**

- Topic routing with the `biohive/` tree (§12.4) and wildcard subscriptions.
- Client ID per agent; last-will message announcing disappearance.
- Heartbeats every 5 s; offline after 3 missed.
- Message envelope v2 (§12.2).
- Acknowledgement and retry with backoff for important commands (AWARD, CONFIRM); unacknowledged-message monitor.
- Duplicate detection by `message_id`; idempotent handlers.
- QoS 0 for position and telemetry; QoS 1 for everything else.
- Retained messages for worker status, zone status, forecasts and active signals, always with an MQTT 5 message-expiry interval; clearing publishes an empty retained payload.
- Persistent sessions for brief disconnects.
- ACLs: a zone agent publishes only to its own zone topics, the topics of zones it is advertising to, and shared task topics.
- Metrics: connected clients, message rate, dropped messages, latency, messages per task.
- Fault injection (delay, loss, partition) in both modes.

### 14 – Database and Event History

**Purpose:** persistent data and auditable history. **PostgreSQL** in both modes (Docker Compose). Agents reach it only through the Ledger and service APIs.

**Features**

- All tables in §13.
- Transactions for reservation, pick confirmation and ownership changes.
- Version columns on tasks, inventory and worker status; CHECK constraints on stock.
- Leases with expiry time.
- Agent snapshots for recovery.
- Append-only event log with time, sim time, actor, correlation and causation IDs.
- Decision records (§10.4).
- Audit log (who, what, old, new).
- Time-series tables for KPIs.
- Latest position live; sampled movement history (one point per 5 s or per node visit).
- Retention (raw messages 7 days, aggregates kept); backup and restore scripts.
- Migrations and seed data.

### 15 – Dashboard and Monitoring Interface

**Purpose:** let managers and operators watch BIO-HIVE work, understand its decisions and run scenarios. React, fed by REST and WebSocket from 18.

| Section | Key features |
| --- | --- |
| A. Warehouse overview | Floor plan; zones; worker and robot positions with battery; active batches and routes; pressure-field heat map; zone load and forecast; alerts |
| B. Agent monitoring | Agents with mode (NORMAL / AUTONOMOUS / DEGRADED / CUSTODY); load; tasks; neighbour links; message log; active signals; autonomy-level counts |
| C. Task allocation | Advertisements; bids with cost breakdown in seconds; chosen worker and reason; holds, leases and reassignments; zone help balance |
| D. Orders | Order intake; progress per order; multi-zone view; exceptions (short picks, returns); packing and dispatch |
| E. Inventory | Search; on-hand, reserved, available per location; totes and staging; low stock with time-to-stock-out; movements |
| F. Analytics | All KPIs in §16.5; live comparison with baselines; parameter drift from online learning |
| G. Simulation controls | Orders; add/remove workers and robots; force load or congestion; block aisle; make workers unavailable; kill coordinator or zone agent; partition bus; message loss; speed; scenario presets; reset |

**Additional features**

- "Why this worker?" panel: every candidate's cost terms in seconds, removed candidates and the constraint that removed them.
- Decision chain view: follow causation IDs from order to dispatch.
- Prediction view: predicted vs actual ETA for finished tasks.
- Counterfactual: what baseline B1 would have chosen.
- Event timeline replay for any order.
- Role-based views (viewer, operator, manager, demo).
- CSV export of KPI results.

---

## 9. Supporting components (16–24, 27)

### 16 – Safety Layer (Must)

- Independent of allocation logic; enforces hard rules even when agents disagree.
- Restricted areas, emergency stop, speed limits, minimum separation, one-way enforcement, robot–human priority.
- **Veto:** any route, reservation or movement that breaks a rule is rejected and logged.
- **Safe fallback:** uncertain sensor or communication data → treat the area as not clear; affected tasks go ON_HOLD.
- Liveness: works with 08 so that safety stops do not cause permanent gridlock (escalation after 10 s).
- Publishes SAFETY_STOP and SAFETY_CLEAR (highest priority topic); consumed by 08, 05, 26 and the simulator.
- Learning never changes safety parameters.

### 17 – Simulation Engine (Must)

- Discrete-event clock (mode A) and scaled real-time clock (mode B, ≤ 10x); deterministic seed.
- Simulated humans and AMRs driven by their Resource Agents: movement on graph edges, handling times with noise, breaks, random delays, battery drain and charging.
- Order generator: Poisson or scripted arrivals, SKU popularity (Pareto), priority mix, multi-zone ratio, daily peaks.
- Fault injectors: worker unavailable, aisle blocked, agent crash, coordinator crash, bus partition, message delay and loss, database unavailable, short stock.
- Scenario scripts for the eight evaluation scenarios (§16.3).
- Same scenario and seed can be replayed against BIO-HIVE and every baseline.

### 18 – API Gateway and Backend Service (Must)

- FastAPI service exposing REST (orders, inventory, workers, tasks, analytics, config, scenarios) and WebSocket (live events).
- Hosts the core services (01–04), the Ledger (10) and 11/23 as modules of one backend in the prototype.
- Bridges bus events to WebSocket channels with filtering and rate limiting.
- Request validation with the shared contract package; pagination; standard error format; API versioning; OpenAPI docs.

### 19 – Configuration and Policy Service (Should)

- Stores all parameters in §15 with scope (global, zone, resource type) and version.
- Named **profiles** (default, tuned-v1, distance-heavy, congestion-heavy) produced by tuning runs, with the run IDs that created them.
- Changes published as CONFIG_UPDATED; agents apply them at the next tick.
- Bounds for every parameter that online learning may change.
- Prototype: YAML files loaded into the database.

### 20 – Security and Access Control (Should)

- Authentication for dashboard users and service accounts.
- Roles: viewer, operator, manager, administrator; simulation and fault controls for operator and above.
- MQTT credentials and topic ACLs per agent; TLS between components in distributed mode.
- Audit of privileged actions (kill agent, change config, cancel order).

### 21 – Observability and Analytics Service (Must)

- Computes all KPIs in §16.5.
- Structured logs, metrics and traces linked by correlation and causation IDs.
- **Runtime invariant monitor** (§17.1): checks every tick; a violation fails the run.
- Scenario run recorder: per-run results with seed, mode, profile ID and git commit.
- Statistical report: means, p50, p95, 95 % confidence intervals, Mann-Whitney U tests.
- Health alerts (bus down, database slow, agent silent).

### 22 – Baseline Controllers (Must)

| Baseline | Definition | Purpose |
| --- | --- | --- |
| B1 Greedy central | A central controller assigns each task to the nearest available eligible worker | Typical simple WMS behaviour |
| B2 Central optimizer | Every tick, a central controller solves the assignment of open tasks to workers with the **same cost function** (Hungarian / min-cost flow), with the same batching | Strong upper reference |
| B3 Non-cooperative zones | BIO-HIVE with advertising, bidding and loans switched off | Shows the value of cooperation |

- Same layout, orders, workers, faults, routing and safety layer.
- Same **information delay**: baselines read the same telemetry stream as the agents.
- Same KPI instrumentation; switchable from the dashboard.

### 23 – Packing and Dispatch Manager (Should, stub allowed)

- Packing stations, packing tasks, capability checks, quantity verification, label and dispatch records.
- Receives orders from 11; marks DISPATCHED; decrements staging stock.
- Prototype stub: fixed packing time per order, one station per zone pair.

### 24 – Replenishment Manager (Could)

- Reacts to LOW_STOCK and time-to-stock-out.
- Creates replenishment tasks (reserve area → pick face) handled by self-selection (07 E) or normal allocation.
- During peaks, defers replenishment unless stock covers less than `replen_critical_cover_min` of forecast demand.

### 27 – Learning and Tuning Service (Should)

- **Offline tuning** with Optuna over parameters in §15 marked *tunable*; objective in §10.2; stores results as profiles in 19.
- **Estimator store** for learned handling times, travel-time corrections and bid win rates, shared by agents.
- **Online adaptation registry:** records every parameter change made during a run, with bounds and reason.
- Reset to profile on request.

---

## 10. Cross-cutting intelligence

### 10.1 Prediction

| Forecast | Method | Used for | Owner |
| --- | --- | --- | --- |
| Order arrivals per zone (5 and 15 min) | EWMA (α = `forecast_alpha`) over arrivals by zone, with Poisson confidence band | Pre-emptive loans, early advertising, replenishment timing | 05, 09 |
| Zone load in 60 s and 300 s | Known tasks + forecast arrivals − available capacity | Advertise decision, FORECAST_UPDATE | 05 |
| Task ETA (travel + handling) | Running mean and variance per worker × SKU class; travel correction per edge | Cost terms, deadlines | 26, 27 |
| Aisle congestion in next 30 s | Reserved slots in the space-time table | Route cost, cost term | 08 |
| Time to stock-out | On-hand / forecast demand rate | LOW_STOCK, replenishment priority | 02, 24 |

**Pre-emptive loans:** when a zone's 300 s forecast load is below `loan_offer_below` and a neighbour's is above `loan_request_above`, the low-load zone offers an idle worker; the neighbour accepts if the predicted benefit exceeds the travel time. The worker moves to the border area before the spike.

### 10.2 Learning

**Layer 1 – Offline tuning (Must).** Optuna searches the tunable parameters in the simulator (mode A).

```text
objective = mean_order_time + 0.5 · p95_lateness + 2 · messages_per_task_penalty
            averaged over tuning seeds × scenarios 1–4
```

Tuning seeds are kept separate from evaluation seeds. The best result becomes a named profile.

**Layer 2 – Online adaptation (Should).** During a run, within bounds set in 19:

- ETA and handling-time estimators (always on).
- Response thresholds θ (07 E).
- Advertise margin chosen by an ε-greedy bandit among 15 / 30 / 60 s; reward = on-time completion − 0.1 × messages used.

Every change is logged; the dashboard shows drift; operators can reset.

**Layer 3 – Reinforcement learning (Could, after the prototype).** A learned advertise/keep policy trained in mode A. Not in the two-week critical path.

### 10.3 Autonomy ladder

| Level | Situation | Who decides | Example |
| --- | --- | --- | --- |
| L0 | Normal | Zone Agent assigns; Resource Agent executes | Pick within a zone |
| L1 | Local overload or missing capability | Zone Agents negotiate | Advertise, bid, loan |
| L2 | Negotiation fails (no bids at max hops) or competing requests | Global Coordinator arbitrates between zones | Zone priority ranking |
| L3 | Warehouse-wide constraint | Global Coordinator re-plans | Dock limit, URGENT re-rank |
| L4 | Safety or unknown failure | Safety Layer / human operator | Emergency stop, manual override |

Each escalation publishes ESCALATED with level and reason. KPI: autonomy share = decisions at L0–L1 / all decisions.

### 10.4 Explainability

Every agent decision produces a decision record:

```json
{
  "decision_id": "DEC-C-004512",
  "agent": "zone-agent-C",
  "sim_time": 1532.0,
  "type": "ASSIGN",
  "subject": "TASK-501",
  "beliefs_used": [{"key": "aisle:C-04:field", "value": 0.91, "age_s": 2, "confidence": 0.95}],
  "options": [{"worker": "W4", "cost_s": 50.6, "terms": {"travel": 30, "queue": 0, "cong": 0, "handle": 20, "load": 0.6}}],
  "removed": [{"worker": "W7", "constraint": "BATTERY_INSUFFICIENT"}],
  "chosen": "W4",
  "reason": "lowest cost",
  "outcome": {"predicted_finish": 1582.6, "actual_finish": null}
}
```

The outcome is filled in when the task finishes, which shows how accurate the agent's predictions were.

### 10.5 Optional operator assistant

A language-model assistant may answer operator questions from decision records and incidents, draft incident summaries and suggest scenarios. It is read-only and outside the control loop: never in allocation, routing or safety.

---

## 11. Automated exception handling

| Exception | Detected by | Automatic response | Owners |
| --- | --- | --- | --- |
| Short pick | Resource Agent line confirm | Adjust stock; flag location for cycle count; re-bind remaining qty to another location; new pick task for the same order | 02, 05 |
| Damaged item | Resource Agent or verification | Move to quarantine; re-pick; incident | 02, 11 |
| Order cancelled after some picks | 03 | Cancel open tasks; RETURN_TO_STOCK task for picked lines | 03, 10 |
| Order quantity reduced | 03 | Partial cancellation as above | 03, 10 |
| Worker silent mid-task | Lease expiry | Task → AVAILABLE with remaining qty; tote recovery task if the tote holds items | 10, 12 |
| AMR battery low mid-task | Resource Agent | Finish if energy allows; else hand off at nearest node and go to charger | 26, 07 |
| Aisle blocked | Safety / signal | Close edge; re-plan all affected routes; re-score affected tasks | 06, 08, 16 |
| Deadlock | 08 wait-for graph | Lowest-priority mover backs off to passing node | 08 |
| URGENT order | 03 | Re-rank; pre-empt only not-started low-priority work | 09, 05 |
| Zone agent crash | Heartbeat | Neighbour custody of AVAILABLE tasks after timeout | 12, 05 |
| Coordinator crash | Heartbeat | Zones AUTONOMOUS; plans resume on recovery | 12, 09 |
| Database unreachable | Ledger errors | Zones DEGRADED; facts queued | 05, 12 |
| Replenishment during peak | 24 | Defer unless cover < critical level | 24 |
| Stock mismatch after recovery | 12 | Database wins; facts replayed; intents recomputed | 12 |

---

## 12. Shared contracts

All contracts live in one Python package, `biohive-contracts` (pydantic models for messages, events, states and config keys), frozen on day 1 and imported by every component.

### 12.1 Time

- `Clock.now()` returns sim seconds since scenario start; `Clock.sleep(s)` and `Clock.schedule(at, cb)` use sim seconds.
- All durations in this specification are sim seconds.
- Wall-clock time is recorded only for latency measurement.

### 12.2 Message envelope v2

```json
{
  "message_id": "MSG-000921",
  "correlation_id": "ORD-1024",
  "causation_id": "MSG-000917",
  "event": "TASK_ADVERTISEMENT",
  "sender": "zone-agent-C",
  "sim_time": 1532.0,
  "expires_at_sim": 1562.0,
  "timestamp": "2026-12-01T17:26:00Z",
  "schema_version": 2,
  "payload": {}
}
```

Rules: unique `message_id`; drop messages past `expires_at_sim`; idempotent handlers; `causation_id` = the message that caused this one; payloads follow the schemas in the contract package.

### 12.3 Payload examples

**Advertisement**

```json
{ "task_id": "TASK-501", "batch_id": null, "origin_zone": "C", "task_type": "PICKING",
  "location": "C-04", "priority": "HIGH", "estimated_duration_s": 8,
  "required_capabilities": ["PICKING"], "deadline_sim": 1652.0,
  "bid_window_s": 2, "hops": 0, "radius": 1 }
```

**Bid** (raw components; the owner computes the cost)

```json
{ "task_id": "TASK-501", "bidder_zone": "A", "worker_id": "W1",
  "components": { "t_travel": 45, "t_queue": 0, "t_cong": 0, "t_handle": 20,
                  "load": 0.20, "cap_match": 1.0, "battery_penalty": 0 },
  "bidder_cost_s": 67.4, "hold_until_sim": 1535.0 }
```

**Signal**

```json
{ "signal_id": "SIG-C-04-0007", "signal": "CONGESTION", "zone": "C", "aisle": "C-04",
  "severity": "WARNING", "field": 0.91, "occupancy": 0.90, "sources": 2,
  "activated_at_sim": 1530.0, "ttl_s": 60 }
```

**Task progress**

```json
{ "task_id": "TASK-501", "worker_id": "W1", "line": 1, "qty_confirmed": 2,
  "remaining_qty": 0, "position": "C-04", "idempotency_key": "W1-TASK-501-L1" }
```

**Forecast**

```json
{ "zone": "C", "load_now": 0.82, "load_60s": 0.91, "load_300s": 0.74,
  "arrivals_5min": 12.4, "idle_workers": 0 }
```

### 12.4 Topic tree

```text
biohive/
├── global/
│   ├── orders              # ORDER_PLAN, order events
│   ├── priorities          # PRIORITY_UPDATE
│   ├── system_status       # SYSTEM_STATUS (retained, expiry)
│   ├── arbitration         # ARBITRATION_DECISION, ESCALATED
│   └── config              # CONFIG_UPDATED
├── zones/{Z}/
│   ├── status              # ZONE_STATUS, heartbeat, mode (retained, expiry)
│   ├── forecast            # FORECAST_UPDATE (retained, expiry)
│   ├── tasks               # TASK_CREATED and status for tasks owned by Z
│   ├── advertisements      # TASK_ADVERTISEMENT addressed to Z
│   ├── bids                # TASK_BID / CONFIRM / DECLINE addressed to owner Z
│   ├── signals/{key}       # signals per aisle, resource or SKU (retained, expiry)
│   ├── assistance          # ASSISTANCE_REQUEST, loan offers
│   └── inventory           # INVENTORY_ALERT, SHORT_PICK
├── resources/{R}/
│   ├── status              # WORKER_STATUS (retained, expiry)
│   ├── location            # position (QoS 0)
│   ├── commands            # AWARD, BID_LOST, SAFETY_STOP for R
│   └── progress            # TASK_PROGRESS, LEASE_RENEWED
├── movement/
│   ├── routes              # ROUTE_UPDATE
│   ├── intent              # MOVEMENT_INTENT (QoS 0)
│   └── alerts              # MOVEMENT_ALERT, DEADLOCK_RESOLVED
├── safety/                 # SAFETY_STOP, SAFETY_CLEAR (highest priority)
├── decisions/{agent_id}    # DECISION_RECORD (QoS 0; also stored)
├── agents/                 # registration, heartbeats, last-will
└── sim/                    # simulation control and fault injection
```

### 12.5 QoS and retention

| Class | QoS | Retained |
| --- | --- | --- |
| Position, intent, decision records | 0 | No |
| Tasks, bids, awards, signals, progress | 1 | Signals only (with expiry) |
| Status (worker, zone, system), forecasts | 1 | Yes (with expiry) |
| Safety | 1, highest processing priority | Active stop retained until clear |

### 12.6 Event catalogue

| Event | Published by | Consumed by |
| --- | --- | --- |
| ORDER_RECEIVED / ACCEPTED / REJECTED / CANCELLED | 03 | 02, 09, 15 |
| ORDER_PLAN, TASK_CREATED, PRIORITY_UPDATE | 09 / 10 | 05, 15 |
| TASK_ADVERTISEMENT | 05 (07) | neighbour 05, 15 |
| TASK_BID, CONFIRM, DECLINE | 05 / 26 | owner 05, 15 |
| AWARD, BID_LOST | owner 05 | 26, bidder 05 |
| TASK_RESERVED, TASK_ACCEPTED | 10 | 05, 04, 15 |
| TASK_PROGRESS, LEASE_RENEWED | 26 | owner 05, 10, 11 |
| TASK_STATUS, TASK_COMPLETED, TASK_FAILED, LEASE_EXPIRED | 10 | 05, 11, 02, 12, 21 |
| CONGESTION, CONGESTION_CLEARED, WORKLOAD_SPIKE, WORKLOAD_NORMAL, LOW_STOCK, EQUIPMENT_FAILURE, ASSISTANCE_REQUEST, AISLE_BLOCKED | 06 | 05, 08, 24, 15 |
| ROUTE_UPDATE, MOVEMENT_INTENT, MOVEMENT_ALERT, DEADLOCK_RESOLVED | 08 | neighbours, 16, 26, 15 |
| WORKER_STATUS, WORKER_OFFLINE, WORKER_LOANED, WORKER_RETURNED | 04 | 05, 12, 15 |
| ZONE_STATUS, ZONE_MODE_CHANGED, FORECAST_UPDATE, AGENT_HEARTBEAT | 05 | 09, 12, neighbours, 15 |
| ESCALATED, ARBITRATION_DECISION | 05 / 09 | 09, 05, 21, 15 |
| INVENTORY_RESERVED / BOUND / RELEASED / PICKED, INVENTORY_ALERT, SHORT_PICK | 02 | 03, 05, 24 |
| RETURN_TO_STOCK_CREATED | 03 | 05, 10 |
| FULFILMENT_PROGRESS, FULFILMENT_COMPLETE | 11 | 03, 09, 23 |
| SAFETY_STOP, SAFETY_CLEAR | 16 | all movers, 05 |
| CONFIG_UPDATED | 19 | all |
| DECISION_RECORD | all agents | 14, 21, 15 |

### 12.7 Task state machine v2

States: CREATED, AVAILABLE, ADVERTISED, BIDDING, RESERVED, ACCEPTED, IN_PROGRESS, ON_HOLD, COMPLETED, CANCELLED, FAILED. Final: COMPLETED, CANCELLED, FAILED.

| From | Event / condition | To |
| --- | --- | --- |
| CREATED | Validated; zone and location bound | AVAILABLE |
| AVAILABLE | Local candidate selected (CAS) | RESERVED |
| AVAILABLE | Advertise rule met (07 C) | ADVERTISED |
| AVAILABLE | Self-selected by a Resource Agent (low-priority types only) | RESERVED |
| ADVERTISED | First bid received | BIDDING |
| ADVERTISED / BIDDING | Window ends, no bids | AVAILABLE (hops + 1; at max → ESCALATED L2) |
| BIDDING | Best bid selected (CAS) | RESERVED |
| RESERVED | Resource Agent confirms within lease | ACCEPTED |
| RESERVED | Lease expires or decline | AVAILABLE (or next-best bid → RESERVED) |
| ACCEPTED | Worker starts | IN_PROGRESS |
| ACCEPTED / IN_PROGRESS | SAFETY_STOP affecting route or location | ON_HOLD (lease paused) |
| ON_HOLD | SAFETY_CLEAR | previous state (lease resumes) |
| IN_PROGRESS | All lines confirmed | COMPLETED |
| IN_PROGRESS | Worker lost or lease expired, some lines done | AVAILABLE with remaining_qty (reassign + 1) |
| ACCEPTED | Worker lost or lease expired | AVAILABLE (reassign + 1) |
| any non-final | Order cancelled | CANCELLED (picked lines → RETURN_TO_STOCK) |
| any non-final | Unrecoverable error or reassign count > limit | FAILED |

A task never leaves a final state and never moves from CREATED straight to COMPLETED. Every transition is atomic and logged.

**Leases:** RESERVED `lease_reserved_s` (10); ACCEPTED and IN_PROGRESS `lease_active_s` (30) renewed every `lease_renew_s` (10); ON_HOLD pauses the lease.

### 12.8 Ledger API and compare-and-set

| Command | Central checks |
| --- | --- |
| `create_task(spec)` | valid order, location bound |
| `reserve_task(task, worker, expected_version, caller_zone)` | legal transition; caller is owner; worker available; worker CAS; one active task per worker |
| `place_hold(worker, task, until)` / `release_hold` | max open holds per worker |
| `transition(task, to, expected_version, caller, reason)` | legal transition; owner; lease valid |
| `renew_lease(task, worker)` | worker is assignee; state ACCEPTED/IN_PROGRESS |
| `confirm_pick(task, line, qty, idempotency_key)` | binding exists; qty ≤ reserved; idempotent |
| `report_fact(fact, idempotency_key)` | applied after outage; database wins on conflict |
| `take_custody(zone_from, zone_to)` | source zone offline > timeout; only AVAILABLE tasks |

```sql
UPDATE tasks
SET state = :to_state, version = version + 1, owner_zone = :owner,
    assigned_worker = :worker, lease_expires = :lease, updated_at = now()
WHERE task_id = :task_id AND version = :expected_version
  AND state = :from_state AND owner_zone = :caller_zone;
-- rowcount = 0 → conflict: reload and decide again; never retry blindly
```

The Ledger enforces consistency only. Allocation, routing and cooperation decisions stay in the agents.

### 12.9 Worker loans

`worker_loans(loan_id, worker_id, from_zone, to_zone, task_or_batch_id, starts_at, ends_at, status)`.
A worker has at most one active loan. A loan ends when the loaned work finishes or after `loan_max_s`; the worker then returns to its home zone queue. Pre-emptive loans (§10.1) use the same record with `task_or_batch_id = null`.

---

## 13. Data model and consistency rules

The database is the authority for stock, task ownership and worker commitments. Zone caches and bus messages are copies.

| Table | Owner | Key fields |
| --- | --- | --- |
| zones | 01 | zone_id, name, neighbor_zones |
| locations | 01 | location_id, zone_id, type, x, y, capacity, passing_node |
| location_edges | 01 | from, to, distance, width, narrow, one_way, restricted, allowed_types |
| products | 02 | sku, name, dims, weight, sku_class, thresholds, handling_flags |
| inventory | 02 | sku, location_id, on_hand, reserved, version |
| sku_reservations | 02 | order_id, sku, qty_soft, status |
| inventory_transactions | 02 | txn_id, sku, location, type, qty, actor, sim_time, idempotency_key |
| orders | 03 | order_id, priority, status, due_at, arrival, ready_at, dispatched_at |
| order_items | 03 | order_id, line, sku, quantity, picked_qty |
| workers | 04 | worker_id, type (HUMAN/AMR), home_zone, allowed_zones, capabilities, shift |
| worker_status | 04 | worker_id, status, location, load, battery, last_seen, version |
| bid_holds | 04 | hold_id, worker_id, task_id, until_sim |
| worker_loans | 04 | loan_id, worker_id, from_zone, to_zone, task_or_batch_id, status |
| tasks | 10 | task_id, order_id, batch_id, type, location, qty, remaining_qty, priority, deadline, state, owner_zone, assigned_worker, lease_expires, reassign_count, hops, version |
| batches | 07 | batch_id, zone, task_ids, sequence, route_time_s |
| task_bids | 07 | bid_id, task_id, bidder_zone, worker_id, components, cost_s, won, sim_time |
| task_history | 10 | task_id, from_state, to_state, actor, reason, causation_id, sim_time |
| agent_status | 05 / 12 | agent_id, zone, mode, last_heartbeat, health |
| agent_snapshots | 25 | agent_id, sim_time, beliefs, queues |
| signals | 06 | signal_id, type, zone, key, severity, field, active, activated_at, ttl |
| forecasts | 05 | zone, sim_time, load_60, load_300, arrivals_5min |
| decision_records | 25 | decision_id, agent, type, subject, payload, outcome |
| estimators | 27 | key (worker × sku_class / edge), mean, variance, n |
| messages | 13 | message_id, topic, event, sender, sim_time (important only) |
| movements | 08 | worker_id, node, sim_time (sampled) |
| incidents | 12 | incident_id, type, detected, impact, action, resolved |
| config | 19 | key, value, scope, profile, version, bounds |
| kpi_runs | 21 | run_id, scenario, mode, controller, seed, profile, commit, metrics |
| audit_logs | 14 | actor, action, entity, old, new, time |

**Consistency rules**

1. Stock reservation, binding, pick confirmation and task state changes are database transactions.
2. Tasks, inventory and worker status rows carry a version; changes succeed only if the version matches.
3. Every owned task state has a lease; an expired lease releases the task automatically.
4. Only the recorded owner zone may change a task (custody transfers ownership explicitly).
5. A worker has at most one active task, one open bid hold and one active loan.
6. Zone caches are refreshed on reconnect and discarded if older than the database.
7. Disconnected agents queue facts and intents separately; facts are replayed in order with idempotency keys; intents are discarded.
8. All events carry correlation and causation IDs, so an order can be traced from arrival to dispatch.

---

## 14. Interaction scenarios

The workflow is not a strict pipeline: signalling, prediction and movement keep running while tasks execute.

### Scenario 1 – New multi-zone order

1. 03 validates ORD-1024 and soft-reserves stock (02).
2. 09 builds the plan: three tasks for zones A, C, D; 10 creates them; 02 binds locations (CREATED → AVAILABLE).
3. Each 05 adds its task to a batch and scores its Resource Agents (07).
4. Best candidate reserved (RESERVED), AWARD sent, Resource Agent confirms (ACCEPTED).
5. 08 plans a space-time route; 16 checks it.
6. Resource Agent picks, confirms lines through the Ledger (stock moves to tote); task COMPLETED.
7. 11 sees all three tasks complete and verified; 23 packs; 03 marks READY_FOR_DISPATCH.

### Scenario 2 – Workload spike in Zone C (octopus + honeybee)

1. 15 tasks reach Zone C; its forecast shows 6 will be late; 06 raises WORKLOAD_SPIKE.
2. Zone C advertises the 5 lowest-priority late tasks to A and D.
3. A and D hold eligible workers and bid with raw components.
4. Zone C scores bids with its own formula, reserves the best, receives CONFIRM; losers get BID_LOST and release holds.
5. The worker is loaned; the coordinator sees only ZONE_STATUS.

### Scenario 3 – Aisle congestion (quorum + starling)

1. C-04 occupancy reaches 90 %; the pressure field passes 0.85 with two sources agreeing; CONGESTION published.
2. 08 in relevant zones raises C-04 edge cost, re-plans, delays non-urgent moves.
3. 07 adds congestion delay to costs; workers routing through C-04 become less attractive.
4. Field falls below 0.60 after the dwell time; CONGESTION_CLEARED; normal routing resumes.

### Scenario 4 – Worker becomes unavailable

1. The Resource Agent stops renewing its lease; 04 marks it OFFLINE after missed heartbeats.
2. The lease expires; 10 returns the task to AVAILABLE with the remaining quantity (reassign + 1); a tote recovery task is created if needed.
3. 07 runs a new allocation; 12 logs the incident.

### Scenario 5 – Global Coordinator failure

1. 12 detects the missing coordinator heartbeat; zones switch to AUTONOMOUS.
2. Zones continue owned work and neighbour bidding; L2/L3 requests are queued.
3. On recovery, 09 rebuilds from the database and processes queued escalations.
4. KPI: resilience R (§16.5).

### Scenario 6 – Multi-zone order with an URGENT re-rank

1. An URGENT order arrives during normal load; 09 publishes PRIORITY_UPDATE.
2. Zones pre-empt only not-started low-priority tasks and allocate the urgent tasks first.
3. 11 releases the urgent order to packing first.

### Scenario 7 – Scale-up

4 → 8 → 16 zones, 20 → 160 resources, same order rate per zone. Measure decision latency, messages per task and completion time against B1 and B2.

### Scenario 8 – Partial network loss

10–30 % message loss and 200–1000 ms delay between two zones. Measure lateness, duplicate-free operation and invariant violations.

---

## 15. Configuration defaults

All values are **starting points for tuning**, not validated figures. *T* = tunable by 27.

| Key | Default | T | Notes |
| --- | --- | --- | --- |
| `tick_s` | 1.0 | | Decision tick |
| `heartbeat_s` / `offline_after_missed` | 5 / 3 | | |
| `lease_reserved_s` | 10 | | |
| `lease_active_s` / `lease_renew_s` | 30 / 10 | | |
| `bid_window_s` | 2 | T | |
| `max_open_bids_per_worker` | 1 | | |
| `max_hops` | 2 | | |
| `max_ads_per_tick` | 5 | T | |
| `reassign_limit` | 3 | | |
| `advertise_margin_s` | 30 | T | Bandit: 15 / 30 / 60 |
| `congestion_activate` / `congestion_recover` | 0.85 / 0.60 | T | |
| `workload_spike` / `workload_recover` | 0.80 / 0.65 | T | |
| `pending_spike` | 10 | T | |
| `zone_load_max` | 1.2 | | Refuse new work above |
| `min_signal_dwell_s` / `signal_refresh_s` | 10 / 5 | | |
| `field_decay_k` | 0.05 /s | T | |
| `quorum_sources` | 2 | | |
| `T_ref_s` | 60 | | |
| `λ_late` / `λ_load` / `λ_cap` / `λ_batt` | 2.0 / 1.0 / 1.0 / 0.5 | T | |
| `α` / `β` / `γ` (route) | 1.0 / 1.0 / 2.0 | T | |
| `reservation_horizon_s` | 20 | | |
| `replan_threshold` | 0.15 | T | |
| `deadlock_backoff_s` | 3 | | |
| `stop_escalate_s` | 10 | | |
| `custody_timeout_s` | 30 | | |
| `loan_max_s` | 600 | | |
| `loan_offer_below` / `loan_request_above` | 0.5 / 0.9 | T | Forecast load |
| `battery_min_for_task` / `battery_opportunity_charge` | 0.25 / 0.60 | | |
| `batch_max_deadline_spread_s` | 120 | T | |
| `forecast_alpha` | 0.3 | T | |
| `θ_learn` / `θ_forget` / `θ_min` / `θ_max` | 0.1 / 0.01 / 0.1 / 1.0 | T | Response thresholds |
| `replen_critical_cover_min` | 15 | | |
| `inbox_high_water` | 500 | | |
| `distributed_max_speed` | 10x | | |

---

## 16. Evaluation plan

### 16.1 Research questions

- RQ1 – Does decentralized cooperative allocation match or beat central control on order completion time and lateness?
- RQ2 – Is BIO-HIVE more resilient to coordinator, agent and network failures?
- RQ3 – How do decision latency and communication cost scale with warehouse size?
- RQ4 – Which bio-inspired mechanism contributes most?

### 16.2 Controllers compared

BIO-HIVE (tuned profile), B1, B2, B3 (§9, component 22), all with equal information delay.

### 16.3 Scenarios

1 Normal · 2 Workload spike · 3 Congestion · 4 Worker unavailability · 5 Coordinator failure · 6 Multi-zone + urgent · 7 Scale-up · 8 Partial network loss.

### 16.4 Ablations

BIO-HIVE with one mechanism off at a time: pressure fields (plain thresholds instead), bidding, congestion-aware routing, prediction, response thresholds, online learning. Report the change in each KPI.

### 16.5 KPIs

| KPI | Definition |
| --- | --- |
| Order completion time | ready time − arrival time (mean, p50, p95) |
| On-time rate | share of orders ready before due time |
| Allocation latency | ACCEPTED time − AVAILABLE time |
| Congestion exposure | worker-seconds on edges with field above activation |
| Resilience R | eligible tasks completed during the outage / eligible tasks; eligible = owned by a zone with a bound location at failure time |
| Messages per task | messages with the task's correlation ID |
| Load balance | coefficient of variation of zone load over time |
| Utilization | busy seconds / on-shift seconds per resource |
| Autonomy share | decisions at L0–L1 / all decisions |
| Prediction quality | mean absolute error of ETA forecasts |
| Invariant violations | count (must be 0) |

### 16.6 Method

- Mode A, 30 evaluation seeds per scenario × controller; tuning seeds separate.
- Report mean, p50, p95 and 95 % confidence intervals; Mann-Whitney U for pairwise comparison.
- Store seed, mode, controller, profile ID and git commit in every `kpi_runs` row.
- Selected scenarios (2, 5, 8) also run in mode B to confirm behaviour with real processes.

### 16.7 Expected outcome (stated in advance)

B2 may beat BIO-HIVE on completion time in normal operation, because it has a global view. BIO-HIVE is expected to do better on resilience, decision latency at scale and graceful degradation. The report should be written around whatever the measurements show; no advantage is assumed.

---

## 17. Testing and runtime invariants

### 17.1 Invariants (checked every tick by 21; a violation fails the run)

1. A task has exactly one owner zone and at most one assigned worker.
2. A worker has at most one ACCEPTED/IN_PROGRESS task, one open bid hold and one active loan.
3. `0 ≤ reserved ≤ on_hand` for every inventory row.
4. A task in a final state never changes.
5. No two movers occupy the same reserved slot.
6. No action is taken on an expired signal.
7. Every READY_FOR_DISPATCH order has all lines picked and verified.
8. Total stock is conserved: Σ on_hand changes only through receive, adjust, quarantine and dispatch transactions.

### 17.2 Test types

| Type | Tool | Scope |
| --- | --- | --- |
| Unit | pytest | Cost function, field update, forecasts, state transitions (every legal and illegal one) |
| Property-based | Hypothesis | State machine and inventory under random order, duplicates and delays |
| Contract | pydantic schemas from `biohive-contracts` | Every message, in every member's CI |
| Integration | Docker Compose | Ledger CAS under concurrent agents |
| Chaos | Simulator fault injectors, mode B | Kill zone agent, kill coordinator, partition bus, 20 % loss, database down |
| Golden scenario | Fixed seeds | KPI ranges; > 5 % regression fails the build |

---

## 18. Technology, build plan and team split

### 18.1 Technology

| Concern | Technology | Components |
| --- | --- | --- |
| Agents | Python 3.12, asyncio, Agent Runtime | 05–09, 12, 25, 26 |
| Contracts | pydantic v2 package `biohive-contracts` | all |
| Backend and Ledger | FastAPI, SQLAlchemy | 01–04, 10, 11, 18, 23 |
| Database | PostgreSQL 16 (Docker) | 14 |
| Messaging | Mosquitto (MQTT 5), aiomqtt; in-memory bus for mode A | 13 |
| Graph and routing | NetworkX | 01, 08 |
| Optimization (baseline B2) | SciPy `linear_sum_assignment` or OR-Tools | 22 |
| Tuning | Optuna | 27 |
| Simulation | Python discrete-event engine | 17 |
| Frontend | React, WebSocket | 15 |
| Metrics and stats | Pandas, SciPy, simple metric tables | 21 |
| Tests | pytest, Hypothesis | all |

### 18.2 Two-week build plan

| Days | Build | Components | Done when |
| --- | --- | --- | --- |
| 1 | Contract package; Docker Compose (Postgres, Mosquitto); config files | 13, 14, 19 | All members import the same package |
| 2–3 | Walking skeleton in mode A: layout, inventory (v2 model), one order → one zone agent → one resource agent → pick → complete | 01, 02, 03, 04, 10, 17, 25, 26 | One order runs end-to-end with decision records |
| 4–5 | Four zone agents, Ledger API with CAS, holds and leases; lease-expiry job | 05, 10, 25, 26 | Invariants 1–4 hold under property tests |
| 6–7 | Pressure fields with hysteresis and quorum; batching; cost in seconds; contract net with holds | 06, 07 | Spike scenario offloads tasks; no double booking |
| 8–9 | Space-time routing, deadlock detection, safety layer; congestion scenario | 08, 16 | Zero collisions over 30 seeds; reroute works |
| 10 | Prediction, pre-emptive loans; mode B with MQTT; failure recovery and custody | 05, 12, 13 | Scenarios 2 and 5 run in both modes |
| 11 | API, WebSocket bridge, dashboard (map, allocation, decisions, orders) | 15, 18, 11 | Decision chain visible for any task |
| 12 | Baselines B1–B3; Optuna tuning run | 22, 27 | Tuned profile stored |
| 13 | Full evaluation: 8 scenarios, ablations, 30 seeds | 21 | KPI tables with confidence intervals |
| 14 | Demo script, report, buffer | all | Demo rehearsed |

**Cut list if late:** response-threshold self-selection, online bandit, scale-up beyond 8 zones, Security (20), Packing beyond stub (23), Replenishment (24).
**Never cut:** Safety Layer (16), invariant monitor, baselines (22), deterministic mode, simulation fault controls.

### 18.3 Team split (4 members)

Effort figures are planning estimates, not measurements.

| Member | Role | Components | Est. days |
| --- | --- | --- | --- |
| M1 | Agent intelligence lead | 25 Runtime, 05 Zone Agent, 06 Signalling, 07 Allocation, 10 state machine (with M3), 27 Learning | 19 |
| M2 | Simulation, movement and safety | 01 Layout, 08 Movement, 16 Safety, 17 Simulation, 26 Resource Agent, 22 Baselines, 24 Replenishment (C) | 19 |
| M3 | Backend, data and orders | 02 Inventory, 03 Orders, 04 Workers, 09 Coordinator, 10 Ledger API, 11 Fulfilment, 14 Database, 18 API, 23 Packing (stub) | 18 |
| M4 | Communication, dashboard and evaluation | 13 Messaging, 15 Dashboard, 12 Failure Recovery, 19 Config, 20 Security, 21 Analytics and invariant monitor, evaluation method | 18 |

**Deliverables and dependencies**

- **M1:** agent runtime; four zone agents; pressure fields; cost-in-seconds allocation with contract net; forecasts; tuning pipeline; tests for every state transition. *Needs:* Ledger (M3), route ETAs (M2), bus (M4).
- **M2:** layouts; simulator with clock, resources, order generator and fault injectors; Resource Agents; space-time routing with deadlock handling; safety layer; baselines B1–B3. *Needs:* award protocol (M1), Ledger (M3), bus (M4).
- **M3:** schema and migrations; v2 inventory model; order intake and cancellation flows; worker registry, holds and loans; Ledger API with CAS and leases; coordinator planning and arbitration; fulfilment; REST API. *Needs:* state machine (M1), simulator events (M2), contracts (M4).
- **M4:** contract package and bus (both modes); topic tree and ACLs; WebSocket bridge; dashboard; failure recovery and custody; invariant monitor; KPI computation, statistics and the comparison report. *Needs:* payloads (all), REST endpoints (M3), simulator controls (M2).

---

## 19. Decisions, assumptions and risks

### 19.1 Decisions taken in v2.0

| Question | Decision | Reason |
| --- | --- | --- |
| Zones and workers in demo | 4 zones × 5 resources (3 humans + 2 AMRs); 16 zones for scale tests | Easy to watch; enough to show cooperation |
| Humans and robots | Both, as Resource Agents | Makes automation visible; battery adds real constraints |
| Coordinator process | Separate process | Needed for the coordinator-failure scenario |
| Database | PostgreSQL from day 1 | Concurrency and outage tests |
| Baselines | B1, B2 and B3 | One weak, one strong, one ablation |
| Agent framework | Plain asyncio with the runtime (25) | Full control and a deterministic mode |
| Time scale | Mode A for experiments; mode B ≤ 10x for demo | Reproducible results and a believable live demo |

### 19.2 Assumptions

- All thresholds, weights and timeouts are starting values for experiments.
- No advantage over the baselines is assumed; it must be measured.
- Simulated humans follow simplified behaviour (accept probability, handling-time noise).
- Simulation results may not represent real warehouse complexity.

### 19.3 Risks

| Risk | Impact | Mitigation |
| --- | --- | --- |
| Integration late in the plan | Demo fails | Contracts on day 1; walking skeleton by day 3 |
| Too many components for two weeks | Unfinished core | Cut list; stubs for 20, 23, 24 |
| Deadlocks in narrow aisles | Frozen simulation | Space-time reservations, wait-for graph, passing nodes |
| Non-reproducible results | Weak evaluation | Mode A, fixed seeds, recorded commits |
| B2 outperforms BIO-HIVE | Weaker headline | Report honestly; focus on resilience and scale (RQ2, RQ3) |
| Online learning drifts badly | Poor KPIs mid-run | Bounds, logging, reset to profile |
| MQTT latency at high speed-up | Missed bid windows | Cap mode B at 10x; experiments in mode A |

---

## Appendix A – Source inconsistencies and resolutions

| Item | Source A | Source B | Resolution |
| --- | --- | --- | --- |
| Task states | Concept paper: 6 | Component list: 10 | 11 states (v2 adds ON_HOLD), §12.7 |
| Signal names | CONGESTION, RECOVERY | CONGESTION_ALERT, CONGESTION_CLEARED | CONGESTION / CONGESTION_CLEARED; RECOVERY is the generic clear |
| Worker status | 7 states | Example JSON uses AVAILABLE only | 8 states (adds CHARGING), §4/04 |
| Inventory authority | Zone Agents maintain inventory | Inventory Manager is system of record | Database authoritative; zones cache read-only |
| Order intake | Coordinator receives orders | Order Manager is entry point | Order Manager validates; Coordinator plans |
| Allocation weights | Lowest score | "Configurable" without values | Cost in seconds with tunable λ values |
| Decentralized allocation | Zones bid | Worker scoring inside a zone | Both, plus worker self-selection |
| Coordinator and workers | Never selects workers | Resolves conflicts for a scarce worker | Arbitrates between zones only |

## Appendix B – Changes from v1.0

| Area | v1.0 | v2.0 |
| --- | --- | --- |
| Components | 24 | 27 (adds 25 Agent Runtime, 26 Resource Agent, 27 Learning and Tuning) |
| Rules | 10 | 14 (executor reports/owner writes, facts vs intents, one clock, learning inside rules) |
| Inventory | Available rose after a pick | Pick moves stock to tote; two-step reservation |
| Scoring | Normalized per candidate set; not comparable across zones | Cost in seconds; owner re-scores raw components |
| Cross-zone award | One step | Contract net with worker holds and confirmation |
| Leases | RESERVED only | All owned states, renewed by Resource Agents |
| Signals | Threshold + hysteresis | Decaying pressure fields, quorum, dwell time, relevance |
| Movement | Pairwise yielding | Space-time reservations, deadlock detection, liveness |
| Intelligence | Reactive thresholds | Beliefs, forecasts, pre-emptive loans, tuning and online learning, autonomy ladder |
| Exceptions | Happy path | Automatic handling for 14 exception types |
| Database | SQLite first | PostgreSQL via Ledger API |
| Time | Mixed wall and sim time | One clock; deterministic and distributed modes |
| Topics | Global advertisements | Per-zone advertisements and per-resource commands; MQTT 5 expiry |
| Evaluation | One baseline | Three baselines, ablations, 8 scenarios, 30 seeds, confidence intervals |
| Testing | State machine tests | Runtime invariants, property-based, contract, chaos, golden scenarios |

## Appendix C – Glossary

| Term | Meaning |
| --- | --- |
| AMR | Autonomous mobile robot |
| ATP | Available to promise (stock that can still be reserved) |
| Batch | Group of tasks done by one worker on one route |
| CAS | Compare-and-set: update only if the version is unchanged |
| Contract net | Advertise → bid → award → confirm protocol |
| Custody | Temporary ownership of a failed zone's waiting tasks by a neighbour |
| Fact / intent | Something that physically happened / a plan not yet carried out |
| Hold | Temporary claim on a worker while a bid is open |
| Lease | Time-limited ownership that must be renewed |
| Ledger | Service that enforces consistency rules on shared state |
| Pressure field | Decaying value that collects evidence of a condition |
| Quorum | Several independent sources agreeing before escalation |
| Response threshold | A worker's personal level of stimulus needed to take a task type |
| Sim time | Simulated seconds from the scenario clock |
