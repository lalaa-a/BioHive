---
name: biohive-orientation
description: Orient in the BioHive repository before working on it. Use at the start of a task, or when asked how the project is structured, how to run it, or what is built.
---

# BioHive orientation

1. Read `AGENTS.md`, then `docs/architecture.md`.
2. Check the branch: `git status -sb`. Work branches from `dev`.
3. Confirm a clean baseline from the repository root: `python -m pytest -q` and
   `python run_demo.py`. The demo should end with `Invariant violations: none` and
   `Contract errors on the bus: none`.
4. The tests do not change tracked files. If `git status` shows changes you did not make, report them.
5. Pick work from `docs/tasks.md`. Check `docs/scope.md` and `docs/architecture-review.md` first.

## Where things are

| Looking for | File |
| --- | --- |
| States, events, zones, modes | `biohive_contracts/enums.py` |
| Message fields | `biohive_contracts/models.py` |
| Envelope, `route()`, `SCHEMA_VERSION` | `biohive_contracts/envelope.py` |
| Topics, QoS, retain, TTL | `biohive_contracts/topics.py` |
| Legal task moves | `biohive_contracts/state_machine.py` |
| Parameters, bounds, tunable flags | `biohive_contracts/config.py` |
| The cost function in seconds | `biohive_contracts/scoring.py` |
| Every change to shared state | `biohive_core/ledger.py` |
| Tables and database rules | `schema.sql` (SQLite and PostgreSQL) |
| Demo warehouse | `seed.py` |
| Agent base: inbox, beliefs, decisions | `biohive_sim/runtime.py` |
| Zone agent, contract net, signals, allocation | `biohive_sim/zone_agent.py`, `contract_net.py`, `signalling.py`, `allocation.py` |
| Workers and robots | `biohive_sim/resource_agent.py` |
| Orders, leases, fulfilment, coordinator | `biohive_sim/services.py` |
| Building and stepping a run | `biohive_sim/sim.py`; scenarios in `scenarios.py` |
| Runtime invariants and KPIs | `biohive_sim/invariants.py`, `kpis.py` |
| Central baselines | `biohive_sim/baselines.py` |
| Safety agent and stops | `biohive_sim/safety.py`; stops are kept in the `safety_stops` table |
| Live API for the dashboard | `biohive_api/server.py`; sign-in and roles in `biohive_api/auth.py` |
| Operator dashboard | `dashboard/` (React); browser tests in `dashboard/e2e/` |
| CI | `.github/workflows/ci.yml` |
