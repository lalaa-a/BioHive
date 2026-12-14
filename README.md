# BIO-HIVE v2.0 – contracts, ledger and reference agents

This project implements the shared contract and a working mode-A system for **BIO-HIVE System Specification v2.0**. It replaces the v1 `contracts_data_models` project. What changed and how to port your code is in [MIGRATION_v1_to_v2.md](MIGRATION_v1_to_v2.md).

It contains:

- **`biohive_contracts/`** – the shared contract every team member imports. It covers events, payload models, the message envelope, topics, the state machine, configuration and the cost function.
- **`biohive_core/`** – the database wrapper and the **Ledger API**, the only way agents change shared state. It runs on both SQLite and PostgreSQL.
- **`biohive_sim/`** – the simulator and reference agents:
  - Agent Runtime, Zone Agents, Resource Agents, core services and the Global Coordinator
  - centralized baselines and the invariant monitor
  - KPIs and scenarios
  - an in-memory bus, plus a real MQTT 5 bus
- **`schema.sql`, `seed.py`** – one database schema for both SQLite and PostgreSQL, plus the demo warehouse.
- **`run_demo.py`, `run_eval.py`, `tune.py`, `export.py`** – a timeline viewer, the evaluation runner (with confidence intervals and ablations), offline Optuna tuning, and a script that regenerates fixtures and schemas.
- **`docs/member1_decisions.md`** – every Member 1 design decision and why; **`results/`** – saved evaluation tables.
- **`tests/`** – 203 tests (157 run anywhere; the other 46 need PostgreSQL or an MQTT broker):
  - contract tests
  - ledger tests (on SQLite, and on PostgreSQL when it is available)
  - property-based tests
  - scenario tests
  - MQTT tests
  - component tests for the runtime, signalling, allocation, contract net, zone recovery and learning

## Quick start

```bash
pip install -r requirements.txt
python -m pytest -q                         # 185 pass; 48 Postgres and MQTT tests skip without their servers
python run_demo.py                          # ORD-1024 through zones A, C and D
python run_demo.py --scenario workload-spike --decisions     # contract net, with every decision explained
python run_demo.py --list                   # all 19 scenarios
python run_eval.py --seeds 10               # BIO-HIVE vs B1 / B2 / B3, mean +/- 95 % CI
python run_eval.py --ablations --jobs 8     # BIO-HIVE with one mechanism off at a time
python run_eval.py --profile tuned-v1       # every run uses config/profiles/tuned-v1.json
python tune.py --trials 60 --jobs 8         # Optuna TPE on tuning seeds 100+, writes config/profiles/tuned-v1.json (resumable)
python seed.py --layout=loops               # demo warehouse with cross-aisles (routes can avoid congestion)
python export.py                            # regenerate fixtures/, schemas/, config/default.json
```

Only the MQTT broker (`docker compose up -d mosquitto`, needs `paho-mqtt`):

```bash
BIOHIVE_MQTT=localhost:1883 python -m pytest -q tests/test_mqtt.py   # 5 tests, about 3.5 minutes
```

Any scenario can run over the broker with `SCENARIOS[name](seed=1, mqtt={"host": "localhost", "port": 1883, "client_id": "sim"})`. Network timing makes these runs non-deterministic, so the evaluation (`run_eval.py`) always uses the in-memory bus.

With PostgreSQL and Mosquitto running (`docker compose up -d`):

```bash
BIOHIVE_PG_URL=postgresql://biohive:biohive@localhost:5432/biohive \
BIOHIVE_MQTT=localhost:1883 python -m pytest -q          # all 233 tests, the ledger tests on both databases
```

## Dashboard

```bash
(cd dashboard && npm install && npm run build)  # build first: the API serves dashboard/dist if it exists at start
uvicorn biohive_api.server:app --port 8000      # runs the simulation in real time; open http://localhost:8000
```

The dashboard shows the floor, orders, tasks, zones, the bus and agent decisions, and lets an operator submit
orders, inject faults and send safety stops. See [dashboard/README.md](dashboard/README.md).

Without tokens it answers only this machine. To host it for others (operator and viewer tokens, HTTPS through
Caddy, a Docker image), see [docs/hosting.md](docs/hosting.md).

## How it fits together

```text
 resources (26) ──CONFIRM / TASK_PROGRESS──▶ owner Zone Agent (05/06/07) ──Ledger commands (CAS)──▶ DB
      ▲  │ renew_lease / confirm_line                    │  ▲
      │  └───────────────────────────────▶ Ledger API ◀──┘  │ ADVERTISE / BID / AWARD / BID_LOST
      └──── AWARD (resources/<R>/commands) ─────────────────┘ with neighbour zones
 Global Coordinator (09): plans orders into tasks, ranks ZONES on escalation, never picks workers
 Core services (02/03/04/10/11): orders, lease and hold expiry, worker telemetry, fulfilment
```

- **Rule 11 (executor reports, owner writes).** A Resource Agent confirms only its own lines and renews its own lease. Every state change of a task is made by its owner zone.
- **Ledger.** Every command runs in one transaction with compare-and-set. A command that loses a race raises `Conflict`; one that breaks a rule raises `Rejected`. The database adds its own guards: CHECK constraints, and unique indexes that allow one live task per worker, one open bid hold per worker, and one active loan per worker.
- **Allocation.** Cost is measured in seconds and computed with one shared formula, so bids from different zones can be compared. Hard constraints (status, capability, battery, holds) are checked first, and every candidate they remove is recorded with the reason.
- **Contract net.** The owner zone advertises a task to its neighbours. A neighbour bids only after placing a hold on one of its workers. The owner scores the raw cost components itself, reserves the winner, sends AWARD, and waits for CONFIRM. Losing bidders receive BID_LOST and release their holds.

## What each spec component maps to

| Spec component | Code | Status |
| --- | --- | --- |
| 01 Layout | `seed.py`, `world.py` | Graph, narrow aisles, passing nodes, totes, staging |
| 02 Inventory | `ledger.py` (accept / plan / confirm_line / report_short / dispatch) | v2 model, two-step reservation, idempotent |
| 03 Orders | `services.CoreServices.submit_order / cancel_order` | Validation, rejection, cancellation with returns |
| 04 Workers | `services.CoreServices` worker manager | Telemetry, OFFLINE after 3 missed heartbeats |
| 05 Zone Agent | `zone_agent.py` | Full loop, modes, custody, self-protection, URGENT pre-emption, arbitration follow-up, snapshots and recovery |
| 06 Signalling | `signalling.py` | Pressure field from three evidence kinds, hysteresis, dwell, quorum, refresh, LOW_STOCK, relevance |
| 07 Allocation | `zone_agent.py`, `contract_net.py`, `allocation.py`, `scoring.py` | Cost in seconds, look-ahead (queued) reservations, batching with route optimisation, contract net with holds and expected-gain advertising, runner-up on decline, pre-emptive loans, response thresholds |
| 08 Movement | `movement.py`, `world.route`, `resource_agent._walk / _gate` | Route cost α·L + β·G + γ·K, space-time reservations over the horizon, a hard gate (one mover in a narrow aisle), yield order (URGENT, humans before robots, lower ID), wait-for-graph deadlock detection with back-off into a passing node, refresh at 3 s and STOPPED alert at 10 s, re-plan only past the threshold, MOVEMENT_INTENT and speed matching in wide aisles, ROUTE_UPDATE, invariant 5 |
| 09 Coordinator | `services.Coordinator` | Planning by forecast load, PRIORITY_UPDATE, zone arbitration |
| 10 Task lifecycle | `ledger.py` | State machine v2, leases, holds, CAS, history |
| 11 Fulfilment | `services.CoreServices._check_order` | To packing only when every pick and tote recovery is done |
| 12 Recovery | Ledger leases, custody, facts, outage grace | Coordinator, zone, worker, ledger and message-loss scenarios |
| 23 Packing and dispatch (stub) | `ledger.release_to_packing / start_packing / finish_packing / dispatch_order`, `services._pack_and_dispatch` | CONSOLIDATING → PACKING at `pack_stations` stations for `pack_time_s` → quantities verified against staging, label → READY_FOR_DISPATCH → DISPATCHED after `dispatch_after_s` (staging stock leaves) |
| 13 Communication | `bus.py`, `mqtt_bus.py`, `topics.py` | In-memory with faults; real MQTT 5 tested against Mosquitto |
| 14 Database | `schema.sql`, `db.py` | SQLite and PostgreSQL 16, both tested |
| 16 Safety | `safety.py`, `ledger.safety_stop / safety_clear / apply_safety` | Operator stops per target (ALL, ZONE, AISLE, RESOURCE): stored in `safety_stops`, reservations refused, leased tasks ON_HOLD, workers halt, stopped aisles closed to routing. No hazard sensors yet |
| 17 Simulation | `sim.py`, `scenarios.py` | Deterministic per seed, 19 scenarios, fault injection, star or loops layout |
| 19 Config | `config.py` | Defaults, bounds, tunable flags, per-zone overrides |
| 21 Analytics | `kpis.py`, `invariants.py`, `run_eval.py` | KPIs, runtime invariants, CIs, Mann-Whitney |
| 22 Baselines | `baselines.py` | B1 greedy, B2 Hungarian with the same cost, B3 no cooperation |
| 25 Agent Runtime | `runtime.py` | Inbox with back-pressure, strict beliefs, decision records with outcomes, snapshots |
| 26 Resource Agent | `resource_agent.py` | Award / confirm / renew, facts, battery, self-selection |
| 27 Learning | `learning.py`, `tune.py` | Estimators (handling, travel per edge, ETA overhead) persisted with warm start, queue forecast with a seasonal term, ε-greedy margin bandit, audited online changes, Optuna |

## Not implemented yet (honest list)

These parts of the spec have contracts, tables or configuration keys, but no working behaviour in the reference agents:

- **Real packing (23).** Packing is a stub: a fixed time per order at a fixed number of stations, no packers as resources, no carton choice, no carrier hand-off.
- **Movement reservations outside the process (08).** The reservation table is floor state held by the simulator, not Ledger state; agents in separate processes (mode B) would need it on the bus or in the database.
- **Safety sensors (16).** Stops come from an operator (`Simulation.safety_stop`, or SAFETY_STOP from the dashboard). Nothing detects a hazard and raises a stop by itself.
- **Mode B as separate processes.** Every message can go through a real Mosquitto broker (`Simulation(mqtt=...)`), but all agents still run in one process on the sim clock. The next step is one launcher per agent, a scaled real-time clock and PostgreSQL.
- **Multi-line tasks.** A task is still one order line; batching groups tasks, it does not merge them.
- **Security (20), beyond the dashboard.** The dashboard and API have shared operator and viewer tokens ([docs/hosting.md](docs/hosting.md)), not user accounts. The broker still runs without passwords; `deploy/acl.conf` holds the per-agent topic ACLs, not yet enforced.

## Results: a warning before you read them

`run_eval.py` produces real numbers from this toy world:

- 16 resources and 4 zones
- one task per order line
- handling times of 20 s ± 20 %

Use them to compare mechanisms with each other. They are **not** evidence about real warehouses.

The saved tables and a written summary are in [results/README.md](results/README.md); `bash results/run_member1_eval.sh` regenerates them (30 seeds, about 1 hour on 8 cores). In short:

- **Zone-C spike:** BIO-HIVE is faster than B1 and B2 (59.8 s vs 63.7 / 63.3 s, p < 0.001) and travels 60 % less per unit picked. B3 (no cooperation) takes 67.7 s and misses deadlines.
- **Every Member 1 mechanism changes the results in at least one scenario.** The largest effects:
  - batching in the spike: 63.8 → 59.8 s;
  - look-ahead on the loops layout: 52.9 → 43.6 s;
  - URGENT pre-emption: on time 0.83 → 1.0;
  - field signals vs a naive threshold under noise: 129 → 1.7 activations.
- **Honest negatives** (each one is explained in the results summary):
  - Routing around congestion slightly hurts, because simulated congestion costs only a 2 s yield.
  - Batching hurts when the coordinator has failed.
  - The load-spreading term has no measurable effect.
  - Pre-emptive loans help only a little (−0.8 s).
- Under light random load B1 and B2 are slower than BIO-HIVE. They send workers across zones as soon as any worker is free, instead of waiting for a nearby one. That is a property of these simple baselines, not a general result.

## Tests

| File | What it proves |
| --- | --- |
| `test_contracts.py` | Every event has a model and a fixture that validates and routes. It also covers the v2 topics, QoS and retain rules, the state machine (exact transition count), config bounds, and the spec's W1–W4 cost example to the second. |
| `test_ledger.py` | Every rule in spec §12.8 and §13, run on SQLite and on PostgreSQL: the inventory fix, two-step reservation, CAS, holds, leases, decline vs expiry, the reassign limit, short pick, cancellation, safety hold, custody, fact replay, and packing and dispatch (stations, verification, labels, cancellation while packing). Also the Member 1 commands: queued reservation, all-or-nothing batches, pre-emption only before start, one loan per worker, and the zone stock view. |
| `test_movement.py` | Movement and packing: the route risk term, the yield order, bookings and bumping, invariant 5, one mover in a narrow aisle, a constructed deadlock resolved by the lower-priority mover backing off, the STOPPED escalation, re-planning only past the threshold, turning back on an edge, ROUTE_UPDATE and MOVEMENT_INTENT, orders packed at limited stations and dispatched. |
| `test_section06.py` | Section 06 of the brief: the core mechanism under normal load and under stress (+30 % orders, a blocked aisle, wrong stock records), against B1 greedy on the same orders. Every order completes safely, the wrong records are found and corrected, nobody passes through the blocked aisle, and BIO-HIVE beats B1 on cycle time and travel on at least 4 of 5 seeds. `python section06.py` writes the full report to `results/section06.md`. |
| `test_property.py` | Random sequences of ledger commands (Hypothesis) never break an invariant. This test found one real bug, now covered by a regression test: `no_bids` on an ACCEPTED task. |
| `test_scenarios.py` | All scenarios finish with zero invariant violations and zero contract errors. It also checks that cooperation beats B3, that runs are deterministic for a given seed, and that the baselines run cleanly. Three scenarios also run on PostgreSQL. Member 1 scenarios: a pre-emptive loan arrives before a predictable wave, URGENT pre-emption, noisy congestion, the loops layout, multi-line load. |
| `test_mqtt.py` | Retained state and its clearing work on a real broker. A recovered agent gets the retained state it missed while down. The happy, workload-spike (contract net, batching, loans) and zone-failure (crash and recovery) scenarios run over MQTT with zero invariant violations. |
| `test_runtime.py` | Belief confidence and safe defaults, strict belief keys, back-pressure under a flood, decision records with beliefs and outcomes, snapshot and recovery. |
| `test_signalling.py` | The field rises and decays, no flapping, dwell, quorum (three cases), refresh for a late subscriber, LOW_STOCK hysteresis, relevance, a second evidence source, threshold mode flaps more. |
| `test_allocation.py` | Removal reasons, owner rescoring, tie-breaks, look-ahead (beats a far idle worker; queue and load terms recorded), all eight terms in records, batching limits, 2-opt, expected-gain suppression. |
| `test_contract_net.py` | One hold per worker across two advertisements, late bids ignored, runner-up after DECLINE, hops → escalation → arbitration re-advertising, overloaded bidders stay silent, fairness counters. |
| `test_safety.py` | One retained topic per stop target; the ledger refuses covered reservations, holds and resumes leased work, and keeps a hold while another stop still covers it, accepts a pre-stop reservation straight into ON_HOLD; a stopped zone's worker halts where it stands while other zones finish, with no lease expiry; stops and clears missed during a crash or a lost message are recovered. |
| `test_zone_recovery.py` | A zone crash during an open advertisement, a held worker, custody and an in-flight CONFIRM. |
| `test_learning.py` | Estimators, persistence and warm start, travel learning, the seasonal queue forecast, the bandit, the audit registry. |
| `test_api.py` | The dashboard API: orders picked to ready, safety stop and clear, a stop lost on the bus reported as 503, a stop sent while the ledger is down reported as pending, command parameters checked before anything is published (including a partition of a zone with itself), the network partition shown in the snapshot, stock per location agreeing with the per-SKU totals and following a pick, cross-origin actions refused, the live stream and reset. |
| `test_auth.py` | Hosting: tokens checked at start, nothing but sign-in reachable without a session, operator and viewer roles (a viewer's actions refused), bearer tokens, forged, expired and stale sessions refused, the guessing limit (sign-in and bearer tokens), malformed credentials refused without a crash, local mode answering only this machine and refusing DNS rebinding, a trusted proxy without a token refused at start, health failing on a simulation error, security headers. |
| `dashboard/e2e/` | 25 browser tests (Playwright) against the real API, run hosted with tokens: sign-in (a wrong token, reload, sign-out), a viewer with no controls whose actions are refused, and every operator action: orders (accepted, rejected, cancelled, random, arrivals), pause, step, speed and reset, all three baselines, every fault control (a hidden-stock fault checks only that it is applied), every safety-stop scope including a lost and a pending stop, task detail, events, decisions, KPIs, the 3D view, theme, an unreachable API and a narrow screen. Each test also fails on any page error or ledger invariant violation. Run with `cd dashboard && BIOHIVE_PYTHON=python npm run test:e2e`. |

CI (`.github/workflows/ci.yml`) runs all of this on every pull request: pytest on SQLite, PostgreSQL 16 and Mosquitto, every demo scenario, then the dashboard's lint, generated-type check, build and end-to-end tests, and finally builds the Docker image and checks that it runs read-only and asks for a token.

## Team ownership (spec §18.3)

| Part | Owner |
| --- | --- |
| `runtime.py`, `zone_agent.py`, `allocation.py`, `scoring.py`, `state_machine.py`, `learning.py` | M1 |
| `world.py`, `resource_agent.py`, `baselines.py`, `scenarios.py`, `sim.py`, layout in `seed.py` | M2 |
| `schema.sql`, `db.py`, `ledger.py`, `services.py`, inventory in `seed.py` | M3 |
| `topics.py`, `envelope.py`, `bus.py`, `mqtt_bus.py`, `invariants.py`, `kpis.py`, `run_eval.py`, `config.py`, `deploy/` | M4 |

Do not change a contract on your own. Bump `SCHEMA_VERSION` for any breaking message change, run `python export.py`, and run the tests.
