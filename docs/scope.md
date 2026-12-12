# Scope

## Goal

Orchestrate warehouse picking with cooperating zone agents, so that allocation and recovery do not
depend on a single central controller, and show by evaluation where that beats central baselines.

## In the repository (v2, on `dev`)

- Contract: 62 events, payload models, envelope with simulated time, topics with QoS, retain and TTL,
  the task state machine with ON_HOLD, about 60 parameters with bounds, the shared cost function
- Ledger over SQLite and PostgreSQL 16, one `schema.sql` for both
- Reference agents: runtime, zone agents with contract net and signals, resource agents, core
  services, coordinator, central baselines
- Simulator: 19 seeded scenarios with fault injection, an invariant monitor, KPIs
- Evaluation (`run_eval.py`, results in `results/`) and offline tuning (`tune.py`)
- MQTT 5 bus tested against Mosquitto; Docker Compose for PostgreSQL and Mosquitto
- Movement slot reservations in the database, with deadlock detection (invariant 5)
- 248 tests (53 of them need PostgreSQL or the broker)

## Planned, not built

- Hazard detection that raises a safety stop by itself (the safety agent and operator stops are built)
- Space-time path planning (reserving time windows along a whole path)
- Agents as separate processes on a real-time clock (mode B)
- Multi-line tasks
- Broker security: passwords and the ACLs in `deploy/acl.conf` (spec component 20)
- Per-person accounts for the dashboard (it has shared operator and viewer tokens)

Built since v2 was merged: the safety agent (spec 16), the API over the database (18) and the
dashboard with simulation controls (15), with token sign-in for hosting (part of 20).

## Limits to keep in mind

The warehouse is a toy: 16 resources, 4 zones, handling times of 20 s plus or minus 20 %. Results
compare mechanisms with each other, not with real sites.

## Open questions for the team

1. What is out of scope?
2. What are the deadline and milestones?
3. Which measures and targets decide that BioHive beats the baselines?
4. Who owns the dashboard and API? The stack is built: FastAPI and React (`dashboard/README.md`).
5. Where will the dashboard be hosted, and who holds the operator token?
6. Where should the project plan and specification live? Only add them to this public repository if
   the team agrees.
