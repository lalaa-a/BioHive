# Architecture

BioHive v2 is built from three packages. `biohive_contracts` says what is stored and sent,
`biohive_core` (the Ledger) enforces consistency, and `biohive_sim` holds the agents and the
simulator. Everything below runs today in mode A: all agents in one process on a simulated clock,
with an in-memory bus or a real MQTT 5 broker, on SQLite or PostgreSQL 16.

## Components

```text
 Global coordinator          Core services                      Dashboard and API (biohive_api/, dashboard/)
 plans orders into tasks,    orders, lease and hold expiry,     Safety agent      (biohive_sim/safety.py)
 ranks zones on escalation   worker telemetry, fulfilment
            \                      |
 ============ message bus: MQTT 5 topics (in-memory in mode A) ============
      |              |              |              |
 Zone agent A   Zone agent B   Zone agent C   Zone agent D    advertise / bid / award between zones
      |   AWARD down, CONFIRM and TASK_PROGRESS up
 16 resource agents: 12 people (W1-W12), 4 robots (R1-R4)
      |                                                  |
      +----- Ledger API (one transaction, CAS) <---------+----- zone agents, core services
                        |
                 Database: stock, tasks, workers, history
```

| Component | Code | Job |
| --- | --- | --- |
| Agent runtime | `biohive_sim/runtime.py` | Inbox drained each tick, expired and duplicate messages dropped, safety and ownership first under back-pressure; beliefs with confidence; decision records; snapshots |
| Zone agent (one per zone) | `zone_agent.py`, `allocation.py`, `contract_net.py`, `signalling.py` | Owns its zone's tasks. Picks the cheapest eligible worker, batches picks, queues look-ahead work, pre-empts for URGENT orders, advertises to neighbours, bids, raises congestion, workload and low-stock signals, takes custody of a silent neighbour's waiting tasks |
| Resource agent (one per worker or robot) | `resource_agent.py` | Confirms or declines awards, walks a congestion-aware route, picks, renews its lease, queues picks as facts when the database is down, self-selects low-priority work when idle |
| Core services | `services.py` | Order intake and cancellation, lease and hold expiry each tick, worker telemetry and offline detection, fulfilment, dispatch |
| Global coordinator | `services.py` | Plans accepted orders into tasks by forecast zone load, sends priority updates, ranks zones when a task is escalated. Never picks workers |
| Ledger | `biohive_core/ledger.py` | The only writer of shared state |
| Safety agent | `safety.py` | Records SAFETY_STOP and SAFETY_CLEAR in the database through the Ledger; covered leased tasks go ON_HOLD with the lease paused and their workers halt; a reconcile every tick means a lost message or a restart cannot leave work stuck |
| API and dashboard | `biohive_api/server.py`, `dashboard/` | Runs one simulation in real time; reads state from the database, forwards the bus over a WebSocket, and sends orders, faults (SIM_COMMAND) and safety stops as an operator would. Token sign-in when hosted (`docs/hosting.md`) |
| Baselines | `baselines.py` | B1 greedy and B2 Hungarian central controllers with the same cost function; B3 is BioHive without cooperation |
| Invariant monitor, KPIs | `invariants.py`, `kpis.py` | A run fails on any invariant violation |

## The Ledger

Every command runs in one transaction with compare-and-set on version columns. A command that lost a
race raises `Conflict`; one that breaks a rule raises `Rejected`. Commands that resources send take an
idempotency key. The database adds its own guards: `CHECK (reserved <= on_hand)`, and unique indexes
allowing one live task, one open bid hold and one active loan per worker.

Ownership (rule 11): only the owner zone changes its task's state. A resource only confirms its own
lines (`confirm_line`, `report_short`) and renews its own lease.

## One order

From `python run_demo.py --scenario happy --verbose` (ORD-1024: SKU-101 x2, SKU-205 x1, SKU-310 x3):

| Sim time | What happens |
| --- | --- |
| 0 s | Core services validate the order and soft-reserve each SKU |
| 1 s | The coordinator plans TASK-501 to 503 in zones A, C and D; the Ledger binds stock to a rack |
| 1 s | Each zone reserves its cheapest worker (10 s lease) and sends AWARD with the whole task |
| 2 s | Workers CONFIRM; tasks become ACCEPTED with a 30 s lease, renewed every 10 s |
| 9 to 12 s | Workers report TRAVEL (trains travel estimates) and STARTED; tasks become IN_PROGRESS |
| 27 to 32 s | `confirm_line` moves stock from rack to tote |
| 28 to 33 s | Owner zones complete the tasks; stock moves from tote to staging |
| 35 s | Core services find every pick done in the database; the order is READY_FOR_DISPATCH |

## Cost and cooperation

Allocation cost is in seconds: travel, congestion delay, learned handling time, queue, load and
battery penalty, from one formula in `scoring.py`, so bids from different zones compare. Hard
constraints (status, capability, battery, holds) remove candidates first and are recorded.

Contract net: an overloaded or late zone advertises a task to its neighbours, only when they are
expected to help. A neighbour bids only after placing a hold on one of its workers in the Ledger. The
owner scores the raw components itself, reserves the winner, sends AWARD and waits for CONFIRM;
losers get BID_LOST and release their holds. A task that nobody takes is escalated after a hop limit.

## Task life cycle

```text
CREATED -> AVAILABLE -> RESERVED -> ACCEPTED -> IN_PROGRESS -> COMPLETED
AVAILABLE -> ADVERTISED -> BIDDING -> RESERVED
RESERVED, ACCEPTED, IN_PROGRESS -> AVAILABLE      lease expired, declined, pre-empted, worker lost
ACCEPTED, IN_PROGRESS <-> ON_HOLD                  safety stop, lease paused
any non-final state -> CANCELLED or FAILED
```

33 legal arrows in `state_machine.py`. A task fails after 3 counted reassignments; a decline or
pre-emption does not count.

## Failure handling

| Failure | Response | Scenario |
| --- | --- | --- |
| Worker lost mid-pick | Lease expires; the task keeps only the remaining units; a tote-recovery task fetches what was picked | `worker-failure` |
| Award never answered | Reserved lease expires; after the limit the task fails and its stock is released | `lease-expiry` |
| Coordinator down | Zones run AUTONOMOUS; new orders wait | `coordinator-failure` |
| Zone agent down | A neighbour takes custody of its waiting tasks and returns them | `zone-failure` |
| Database down | Zones DEGRADED; picks queued as facts and replayed once; leases get grace | `database-down` |
| Lost messages | Agents read the Ledger; reconciliation completes orders | `message-loss` |
| Rack short | Stock adjusted, rest re-bound elsewhere, cycle count created | `short-pick` |
| Order cancelled | Unpicked stock released; return-to-stock tasks for picked units | `cancellation` |

## Topics

`biohive/zones/<Z>/{status,forecast,tasks,advertisements,bids,assistance,inventory,signals/<key>}`,
`biohive/resources/<R>/{status,location,commands,progress}`, `biohive/global/*`,
`biohive/movement/*`, `biohive/safety/<scope>-<target>`, `biohive/decisions/<agent>`, `biohive/agents/<agent>/heartbeat`
and `biohive/sim`. Retained messages always carry an expiry. Per-agent ACLs for a production broker
are in `deploy/acl.conf`.

## Not built

Space-time path planning (movers reserve one aisle at a time); agents as separate processes (mode B);
hazard detection that raises a safety stop by itself; multi-line tasks; broker security; per-person
accounts for the dashboard. See `README.md`, section "Not implemented yet", and `docs/tasks.md`.
