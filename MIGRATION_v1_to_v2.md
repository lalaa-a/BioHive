# Migrating from the v1 contract and toy simulator to v2.0

This lists every change from your `contracts_data_models` project to this one, why it was made (with the review finding or spec section), and what you have to change in code you already wrote.

## 1. Breaking changes at a glance

| Area | v1 | v2 | Why | What you change |
| --- | --- | --- | --- | --- |
| Time in payloads | `datetime` fields (`deadline`, `activated_at`, `last_updated`, `lease_expires_at`…) | sim seconds as `float` (`deadline_sim`, `activated_sim`, `sim_time`, `lease_expires_sim`) | Rule 13, one clock (finding M2) | Use `clock.now()` (a float) everywhere |
| Envelope | `timestamp`, `expires_at`, schema 1 | + `causation_id`, `sim_time`, `expires_at_sim`, schema **2**; `timestamp` kept for latency only | Expiry decided on the sim clock; decision chains | `make_envelope(..., sim_time=clock.now())`; `env.is_expired(clock.now())` |
| Bid | `score` + normalised `ScoreTerms` (0–1) | raw `CostComponents` in seconds + `hold_until_sim`; the **owner** computes the cost | Normalised scores were not comparable across zones (C2) | Send components; score with `biohive_contracts.cost_seconds()` |
| Award | `TASK_RESERVED` told the worker | `AWARD` to `resources/<R>/commands` with the full task; `CONFIRM` / `DECLINE` back to the owner zone | Contract net with confirmation (C3); a worker never needs a missed `TASK_CREATED` | Resource code listens for `AWARD` |
| Topics | `tasks/advertisements` (global), `workers/<id>/…` | `zones/<Z>/advertisements`, `zones/<Z>/bids`, `zones/<Z>/tasks`, `resources/<R>/{status,location,commands,progress}`, `safety/<scope>-<target>` (one retained stop per target, kept until its SAFETY_CLEAR) | Neighbours only (M4); one owner topic per task | `route(env, zone=target)` for addressed events |
| QoS | 0 / 1 / 2 | 0 / 1 only | Ledger CAS + idempotency make QoS 2 unnecessary (m5) | Nothing, `route()` decides |
| Retained | no expiry | MQTT 5 message expiry = TTL; `clear_retained()` | Restarted agents must not act on stale signals (M3) | Nothing in agents |
| Inventory | `physical`, `reserved`, `picked` on the rack row | `on_hand`, `reserved`; a pick **moves** stock rack → `TOTE-<worker>` → `STAGING-01` | Available stock rose after a pick (C1) | Use the Ledger; never update `inventory` directly |
| Reservation | location reserved on order acceptance | SKU-level soft reservation, location bound at planning | Location choice depends on load at planning time (M8) | `accept_order()` then `plan_order()` |
| Task states | 10 | 11 (+ `ON_HOLD`) | Safety stop pauses a task and its lease (m3) | `ON_HOLD` in dashboards and filters |
| Worker status | 7 | 8 (+ `CHARGING`) | AMR battery | |
| Agent state | `AgentState` ONLINE/DEGRADED/AUTONOMOUS/OFFLINE | `AgentMode` NORMAL/AUTONOMOUS/DEGRADED/CUSTODY/OFFLINE | Spec §7/12 degraded modes | Rename |
| Leases | RESERVED only | every owned state; ACCEPTED / IN_PROGRESS renewed by the Resource Agent | A silent worker held a task forever (C4) | Resource agents call `ledger.renew_lease()` |
| Writes | agents ran SQL on the DB | agents call the **Ledger API**; DB has CHECKs and unique indexes for one task per worker, one hold per worker, one loan per worker | M1, spec §12.8 | Replace `taskdb.transition()` with Ledger commands |
| Database | SQLite only | one portable `schema.sql` for SQLite **and** PostgreSQL 16 | M1 | `Db("postgresql://…")` |
| Config | 17 keys in the DB | ~60 keys in `biohive_contracts/config.py` with bounds and `tunable` flags; profiles | Spec §15, component 19 | `Config()` instead of reading the config table |

## 2. Event changes

**New (22):** `PRIORITY_UPDATE`, `RETURN_TO_STOCK_CREATED`, `AWARD`, `CONFIRM`, `DECLINE`, `BID_LOST`, `TASK_PROGRESS`, `LEASE_RENEWED`, `LEASE_EXPIRED`, `WORKLOAD_NORMAL`, `AISLE_BLOCKED`, `WORKER_LOANED`, `WORKER_RETURNED`, `RESOURCE_HEARTBEAT`, `ZONE_MODE_CHANGED`, `FORECAST_UPDATE`, `ESCALATED`, `ARBITRATION_DECISION`, `DECISION_RECORD`, `DEADLOCK_RESOLVED`, `INVENTORY_BOUND`, `SHORT_PICK`.

**Changed payloads:** `TaskAdvertisement` (`source_zone` → `origin_zone`, + `radius`, `batch_id`, minutes → `estimated_duration_s`), `TaskBid` (components), `TaskReserved`, `TaskAccepted` (+ `owner_zone`), `TaskStatus` (+ `previous`, `owner_zone`), `TaskFailed` / `TaskCancelled` (+ `owner_zone`), `Signal` (+ `field`, `sources`), `WorkerStatusMsg` (+ `home_zone`, `load`, `queue_s`), `ZoneStatus` (`state` → `mode`, + loans), `InventoryEvent` (+ `to_location`), `AssistanceOffer` (+ `to_zone`, `preemptive`), `SimCommand` (validated command list with fault injection).

62 events in total, each with one payload model and one fixture.

## 3. Database changes

| Table | Change |
| --- | --- |
| `inventory` | `physical/picked` → `on_hand`; `CHECK (0 <= reserved <= on_hand)` |
| `sku_reservations` | new: soft reservations |
| `tasks` | + `ON_HOLD`, `source_location`, `remaining_qty`, `picked_qty`, `assigned_worker`, `reservation_id`, `lease_expires_sim`, `lease_paused_s`, `hold_return_state`, `hops`, `batch_id` |
| `task_assignments` | + unique index: one live task per **worker** |
| `bid_holds`, `worker_loans`, `ledger_commands`, `batches` | new |
| `decision_records`, `forecasts`, `estimators`, `agent_snapshots` | new (explainability, prediction, learning) |
| `locations` | + `TOTE`, `STAGING`, `QUARANTINE`, `PASSING` types, `passing_node` |
| `location_edges` | + `width_m`, `narrow`, `allowed_types` |
| `kpi_runs` | + `controller`, `seed`, `profile`, `git_commit` |
| all time columns | `*_sim DOUBLE PRECISION` |

Seed data keeps your IDs (zones, aisles, racks, SKUs, ORD-1024 → TASK-501..503 in zones A, C, D). It adds a second stock location per SKU, a tote per resource, and 16 resources (3 humans per zone + 2 AMRs in zones A and C), per decision 19.1 of the spec.

## 4. Toy simulator → reference agents

| v1 file | v2 file | What changed |
| --- | --- | --- |
| `agent_base.py` | `runtime.py` (component 25) | Belief store with confidence, modes, heartbeats, decision records, crash / recover |
| `sim_worker.py` | `resource_agent.py` (26) | AWARD → CONFIRM, lease renewal, ledger line confirmation, short picks, facts during outages, battery and charging, self-selection by response thresholds, learned handling times |
| `zone_agent_stub.py` | `zone_agent.py` (05/06/07) | Cost in seconds, contract net with holds, pressure fields with hysteresis / dwell / quorum, forecasts, advertising on predicted lateness, escalation, custody, reconciliation |
| `backend_stub.py` | `services.py` (02/03/04/10/11 + 09) | Ledger owner, lease and hold jobs, worker manager, fulfilment, separate Global Coordinator that can crash |
| `taskdb.py` | `biohive_core/ledger.py` | Full Ledger API |
| `bus.py` | `bus.py` + `mqtt_bus.py` | Retained expiry, delay, loss, partitions; real MQTT 5 option |
| `world.py` | `world.py` | Occupancy, forced congestion, blocked aisles, hidden shortages, congestion-aware routes |
| — | `baselines.py`, `invariants.py`, `kpis.py`, `scenarios.py`, `learning.py`, `allocation.py` | New |

## 5. Porting your own code, in order

1. Replace `datetime` with `clock.now()` floats and pass `sim_time=` to `make_envelope`.
2. Replace any direct `UPDATE tasks …` or `UPDATE inventory …` with Ledger commands.
3. Bids: send `CostComponents`; on the owner side call `cost_seconds()`.
4. Resource code: handle `AWARD`, send `CONFIRM`, renew the lease, confirm lines through the Ledger.
5. Subscriptions: use the new topic helpers in `topics.py` (`zone_topic`, `resource_topic`, wildcards).
6. Run `pytest -q`: the contract tests fail on anything you missed.
