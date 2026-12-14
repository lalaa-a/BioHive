# BIO-HIVE: what the spec asks for and what the code does

This report compares `sepc.md` (BIO-HIVE System Specification v2.0, 5 Dec 2026) with the code on `dev` at
`ba87ffe` (14 Dec 2026).

**How this was checked.** Each spec feature was looked up in the code: module docstrings, the Ledger
commands, the events the code actually publishes, the database tables it writes, the configuration keys it
reads, the API routes and the dashboard components. The default demo was run, and ORD-1024 reached
`READY_FOR_DISPATCH` with no invariant violations. The full test suite was not run: this machine is missing
`fastapi`, so `tests/test_api.py` failed to import. "Done" means the code for the feature exists and is
wired in. It does not mean the feature was checked for correctness beyond what the repository's own tests
cover.

**Legend:** ✅ Done · 🟡 Partly done · ❌ Not built

## Summary

The core of the spec is built and tested:

- the contract package
- the Ledger with compare-and-set, leases, holds and idempotency
- zone agents with pressure-field signals and the contract net
- resource agents
- the coordinator
- failure recovery: autonomous, degraded and custody modes, with facts replayed and intents recomputed
- the three baselines
- KPIs with confidence intervals
- Optuna tuning and online learning
- a dashboard with fault controls and safety stops

The largest gaps:

1. **Movement (08):** built on `feat/movement-packing` (space-time reservations, deadlock detection,
   intents, liveness, invariant 5). The reservation table is simulator state, not Ledger state.
2. **Mode B:** agents do not run as separate processes on a scaled real-time clock. MQTT works, but every
   agent still runs in one process.
3. **Safety (16):** stops come from an operator only. There are no hazard sensors, speed limits,
   separation rules or stop escalation.
4. **Replenishment (24):** `LOW_STOCK` never creates a replenishment task. Packing and dispatch (23) is
   built as a stub on `feat/movement-packing`.
5. **Scenario 7 (scale-up):** missing. There is no 8- or 16-zone layout.
6. **Data and observability:** the `incidents`, `movements`, `messages`, `kpi_runs` and `config` tables
   are never written. The congestion-exposure and resilience-R KPIs are not computed.
7. **Security (20):** only shared dashboard tokens. There are no broker credentials, the ACLs are not
   enforced, and there is no TLS between components.

## Status by component

| ID | Component | Status | Built | Missing |
| --- | --- | --- | --- | --- |
| 01 | Layout Manager | 🟡 | Graph with aisles, hubs, passing nodes, narrow aisles, charging, packing, staging and quarantine; neighbour zones; aisle capacity; restricted and one-way edges; `star` and `loops` layouts | LAYOUT_UPDATED (not in the contract); layout validation; JSON/CSV import; small-test and 16-zone layouts; layout versioning; dispatch, break and replenishment-dock areas |
| 02 | Inventory | 🟡 | v2 stock model (a pick moves stock to the tote); two-step reservation; ATP; inventory transactions with idempotency keys; CHECK constraints; short pick (adjust, re-bind, new task, cycle count); per-zone stock view; INVENTORY_RESERVED, BOUND, RELEASED and PICKED; LOW_STOCK | INVENTORY_ALERT is never published (LOW_STOCK is used instead); product dimensions (only weight is stored); manual adjustments and cycle counts from an operator |
| 03 | Orders | 🟡 | Validation and rejection; duplicate order IDs rejected; soft reservation; priorities; cancellation at any stage, with RETURN_TO_STOCK; status history | Partial acceptance or back-order; quantity reduction (partial cancellation) |
| 04 | Workers | 🟡 | Registry; capabilities; status with a version column; telemetry; OFFLINE after 3 missed heartbeats; battery; loans (one per worker); bid holds; load | Shifts and scheduled breaks (the BREAK status exists but is never scheduled); `allowed_zones`; fault codes; capability-change reports |
| 05 | Zone Agent | ✅ | Full loop; zone load and its 60 s and 300 s forecasts; batching; forecast-driven advertising; bidding; pre-emptive loans; URGENT pre-emption of work not yet started; AUTONOMOUS, DEGRADED and CUSTODY modes; escalation; self-protection (`zone_load_max`); snapshots and recovery; decision records | No significant gaps found |
| 06 | Signalling | ✅ | Pressure fields from three evidence kinds; hysteresis; dwell; quorum; refresh; TTL; relevance on the receiving side; WORKLOAD_SPIKE and WORKLOAD_NORMAL; LOW_STOCK; AISLE_BLOCKED; ASSISTANCE_REQUEST; threshold mode for the ablation | EQUIPMENT_FAILURE is never published |
| 07 | Allocation | ✅ | Hard constraints first, with the reason for each removal; cost in seconds (`scoring.py`); route-aware travel; look-ahead (queued) reservations; contract net with holds, owner rescoring, runner-up on DECLINE, hops, escalation and BID_LOST; response-threshold self-selection; batching with nearest neighbour and 2-opt; reassign limit; fairness counters | No significant gaps found |
| 08 | Movement | ✅ | Route cost α·L + β·G + γ·K (`route_alpha/beta/gamma`); space-time reservations within `reservation_horizon_s` with bumping by priority; a hard gate (one mover per narrow aisle); yield order: URGENT, humans before robots, lower ID; wait-for-graph deadlock detection, back-off into the passing node for `deadlock_backoff_s`, DEADLOCK_RESOLVED; refresh after `movement_refresh_s`, MOVEMENT_ALERT kind=STOPPED after `stop_escalate_s`; re-plan only past `replan_threshold`; MOVEMENT_INTENT from the k nearest movers and speed matching in wide aisles; ROUTE_UPDATE; invariant 5 | The reservation table lives in the simulator, not the database (mode B would need it shared); no A* search in time, bookings are made along the shortest path; the `movements` table is never written |
| 09 | Global Coordinator | 🟡 | Plans orders into tasks by forecast load; PRIORITY_UPDATE; arbitration between zones (L2) that never picks workers; SYSTEM_STATUS; can crash and recover | L3 re-planning under global constraints (dock limits, workers on shift); coordinating multi-zone dependencies beyond the order-ready check |
| 10 | Task Lifecycle and Ledger | ✅ | State machine v2 with ON_HOLD; compare-and-set; leases and lease expiry; holds; task history; every command in §12.8, including `report_fact` and `take_custody`, plus extra commands (queued and batch reservations, pre-emption, loans, safety) | Stuck-task detection; task dependencies (for example, replenish before pick); TASK_FAILED and TASK_CANCELLED are never published as events (the states themselves are set) |
| 11 | Fulfilment | 🟡 | An order goes to packing only when every pick and tote recovery is done; FULFILMENT_PROGRESS and FULFILMENT_COMPLETE | Damaged-item detection and re-pick; reports on late or incomplete orders with their reasons |
| 12 | Failure Recovery | 🟡 | Lease-based reclaim; custody with return on recovery; facts replayed and intents discarded; every degraded mode in the table; outage grace | Incident log (the `incidents` table is never written); health score per agent; tracking of unacknowledged messages |
| 13 | Communication | 🟡 | In-memory bus with delay, loss and partition; MQTT 5 bus tested against Mosquitto; topic tree; QoS; retained messages with expiry; clearing retained messages; envelope v2; deduplication | Last-will messages; acknowledgement and retry with backoff (only CONFIRM is resent); persistent sessions; ACLs (`deploy/acl.conf` exists but is not enforced); bus metrics |
| 14 | Database | 🟡 | One `schema.sql` for SQLite and PostgreSQL 16; transactions; version columns; CHECK constraints and unique indexes; leases; agent snapshots; decision records; audit log (online learning changes) | PostgreSQL "in both modes": the default is in-memory SQLite, and PostgreSQL is used only in tests or when passed `db_url`; the `movements`, `messages`, `incidents`, `kpi_runs` and `config` tables are never written; retention, backup and restore; real migrations (only `ADDED_COLUMNS`) |
| 15 | Dashboard | 🟡 | 2D and 3D floor maps with workers, battery, congested and stopped aisles; orders and tasks; zones with mode, load and forecast; bus feed; decisions with cost terms and removed candidates ("why this worker"); KPIs; every simulation and fault control; baseline switch; viewer and operator roles | Inventory view (`GET /api/stock` exists but the UI doesn't use it); pressure-field heat map (aisles show only as congested or not); decision-chain view by causation ID; predicted vs actual ETA view; counterfactual B1 choice; event-timeline replay; CSV export; manager and demo roles; parameter-drift view |
| 16 | Safety Layer | 🟡 | Safety agent; stops per target (ALL, ZONE, AISLE, RESOURCE) stored in the database; covered reservations refused; leased tasks ON_HOLD with the lease paused; workers halt; stopped aisles closed to routing; recovery after a lost message or a restart | Hazard sensors that raise a stop by themselves; speed limits; minimum separation; vetoing routes that break a rule |
| 17 | Simulation | 🟡 | Discrete-event clock; deterministic seeds; resources with handling-time noise and battery; Poisson-like arrivals with a priority mix; seasonal waves; every fault injector in the spec; 19 scenarios; same seed for every controller | Scaled real-time clock for mode B (the API steps the simulation in real time, but agents still share one process); breaks; Pareto SKU popularity; daily peaks |
| 18 | API Gateway | 🟡 | FastAPI: state, layout, KPIs, task detail, stock, decisions, orders (create, random, cancel), controls, commands, safety, WebSocket stream; request validation; OpenAPI docs locally | Separate inventory, worker, analytics, config and scenario resources; pagination; API versioning |
| 19 | Configuration | 🟡 | About 100 parameters with defaults, bounds and tunable flags; per-zone overrides; named profiles (`config/profiles/tuned-v1.json`) | CONFIG_UPDATED is never published (no live changes); profiles are JSON files, not YAML loaded into the database; the `config` table is unused; only one profile exists |
| 20 | Security | 🟡 | Dashboard: operator and viewer tokens, signed sessions, rate limiting, Origin and Host checks, security headers, HTTPS through Caddy | Per-person accounts; manager and administrator roles; MQTT credentials and enforced ACLs; TLS between components; audit log of privileged actions |
| 21 | Analytics | 🟡 | Runtime invariant monitor every tick; most KPIs; run_eval with means, p50, p95, 95 % confidence intervals and Mann-Whitney U | KPIs: congestion exposure and resilience R; storing runs in `kpi_runs` with seed, profile and commit; structured logs and traces; health alerts |
| 22 | Baselines | ✅ | B1 greedy, B2 Hungarian with the same cost function, B3 no cooperation; same telemetry stream, routing and Ledger; selectable from the dashboard | No significant gaps found |
| 23 | Packing and Dispatch | 🟡 | Stub: CONSOLIDATING → PACKING at `pack_stations` stations (highest priority, then oldest) → fixed `pack_time_s` → quantities verified against staging, label `LBL-<order>` → READY_FOR_DISPATCH → DISPATCHED after `dispatch_after_s`, staging stock leaves with DISPATCH transactions; cancellation while packing returns the units | Packers as resources and packing tasks; carton choice; carrier hand-off and dispatch events |
| 24 | Replenishment | ❌ | LOW_STOCK signal with cover; REPLENISHMENT task type; self-selection supports it | Nothing creates replenishment tasks; no deferral during peaks |
| 25 | Agent Runtime | ✅ | Agent loop; belief store with confidence that falls with age; inbox with deduplication, expiry and back-pressure; modes; heartbeats; snapshots; decision records with outcomes | Last-will messages (see 13) |
| 26 | Resource Agent | 🟡 | AWARD, CONFIRM and DECLINE; batches; lease renewal; line confirmation through the Ledger; short-pick reports; facts queued while the Ledger is down; obeys safety stops; AMR battery check and opportunity charging; self-selection; pre-emptive loans | Handing off a task when the battery runs low mid-task; acceptance delay and probability for simulated humans; reports of capability changes and faults |
| 27 | Learning | ✅ | Optuna offline tuning; estimators with warm start; seasonal arrival forecast; ε-greedy advertise-margin bandit; θ adaptation; every change audited | Reset to a profile on request; Layer 3 reinforcement learning (*Could* in the spec) |

## Run modes (§2.4)

| Mode | Status | Notes |
| --- | --- | --- |
| A: deterministic | ✅ | One process, in-memory bus with delay and loss, simulated clock, fixed seed |
| B: distributed | ❌ | All agents still run in one process. MQTT works as a transport (`Simulation(mqtt=...)`), but there is no per-agent launcher and no scaled real-time clock |

## Exceptions (§11)

| Exception | Status |
| --- | --- |
| Short pick | ✅ Adjust stock, re-bind, new task, cycle count |
| Damaged item | ❌ A QUARANTINE location and transaction type exist, but nothing uses them |
| Order cancelled after picks | ✅ RETURN_TO_STOCK tasks |
| Order quantity reduced | ❌ |
| Worker silent mid-task | ✅ Lease expiry, remaining quantity, tote recovery |
| AMR battery low mid-task | ❌ No mid-task hand-off |
| Aisle blocked | ✅ Edge closed, routes re-planned |
| Deadlock | ✅ Wait-for graph; the lowest-priority mover backs off into a passing node |
| URGENT order | ✅ Re-rank and pre-emption of work not yet started |
| Zone agent crash | ✅ Custody |
| Coordinator crash | ✅ Zones AUTONOMOUS |
| Database unreachable | ✅ Zones DEGRADED, facts queued |
| Replenishment during peak | ❌ |
| Stock mismatch after recovery | ✅ Database wins, facts replayed |

## Interaction scenarios (§14 and §16.3)

| No. | Scenario | Status | In code |
| --- | --- | --- | --- |
| 1 | New multi-zone order | ✅ | `happy` (picked, packed and dispatched, on space-time routes) |
| 2 | Workload spike | ✅ | `workload-spike` |
| 3 | Aisle congestion | ✅ | `congestion`, `noisy-congestion`, `congestion-loops` |
| 4 | Worker unavailable | ✅ | `worker-failure`, `lease-expiry` |
| 5 | Coordinator failure | ✅ | `coordinator-failure` |
| 6 | Multi-zone with URGENT re-rank | ✅ | `urgent-preemption` |
| 7 | Scale-up (4 → 8 → 16 zones) | ❌ | Not built |
| 8 | Partial network loss | 🟡 | `message-loss`: 20 % loss on every message, not 10–30 % loss with 200–1000 ms delay between two zones |

Extra scenarios not in the spec: `stock-conflict`, `zone-failure`, `short-pick`, `safety-stop`, `cancellation`,
`database-down`, `random-load`, `random-load-multiline`, `predictable-wave`.

## Runtime invariants (§17.1)

| No. | Invariant | Status |
| --- | --- | --- |
| 1 | One owner zone, at most one worker | ✅ |
| 2 | One active task, one hold and one loan per worker | ✅ |
| 3 | `0 ≤ reserved ≤ on_hand` | ✅ |
| 4 | A final state never changes | ✅ |
| 5 | No two movers in one reserved slot | ✅ Checked every tick on the reservation table |
| 6 | No action on an expired signal | ✅ Enforced in each agent's inbox |
| 7 | READY_FOR_DISPATCH means every line was picked | ✅ |
| 8 | Stock is conserved | ✅ |

## KPIs (§16.5)

| KPI | Status |
| --- | --- |
| Order completion time (mean, p50, p95) | ✅ |
| On-time rate | ✅ |
| Allocation latency | ✅ |
| Congestion exposure | ❌ |
| Resilience R | ❌ |
| Messages per task | ✅ |
| Load balance (CV) | ✅ |
| Utilization | ✅ |
| Autonomy share | ✅ |
| Prediction quality (ETA MAE) | ✅ |
| Invariant violations | ✅ |

## Testing (§17.2)

| Type | Status |
| --- | --- |
| Unit | ✅ |
| Property-based (Hypothesis) | ✅ |
| Contract | ✅ |
| Integration (PostgreSQL in Docker) | ✅ In CI |
| Chaos in mode B | 🟡 Faults are tested in mode A; a few scenarios run over a real broker, but not as separate processes |
| Golden scenarios (fail on a > 5 % KPI regression) | ❌ |

## Contract items defined but never used

These are in `biohive_contracts`, but no running code publishes or reads them:

- **Events:** TASK_FAILED, TASK_CANCELLED, EQUIPMENT_FAILURE, INVENTORY_ALERT, CONFIG_UPDATED
- **Config keys:** `tick_s`, `distributed_max_speed`.
  `max_open_bids_per_worker` is enforced by a unique index, so it is fixed at 1.
- **Tables:** `movements`, `messages`, `incidents`, `kpi_runs`, `config`. `agent_status` is only seeded.

## Suggested order for the gaps

This follows the spec's "never cut" list (§18.2) first, then the M (must-have) components:

1. **Safety (16):** liveness escalation and route veto. The spec lists safety as never cut.
2. **Movement (08):** done on `feat/movement-packing`. Next: share the reservation table for mode B.
3. **KPIs:** congestion exposure and resilience R, which RQ2 needs. Write `kpi_runs` with seed, profile and
   commit.
4. **Scenario 7 (scale-up)**, which RQ3 needs, and the full version of scenario 8.
5. **Incident log (12)** and the missing events: TASK_FAILED, INVENTORY_ALERT, EQUIPMENT_FAILURE.
6. **Mode B:** per-agent processes and a scaled real-time clock.
7. On the spec's cut list if time is short: real packing beyond the stub (23), replenishment (24), security (20) beyond the
   dashboard, and the remaining dashboard views.
