# Tasks

Proposed from the review of v2 (`docs/architecture-review.md`); the team has not agreed priorities.
Owners follow the table in `README.md` ("Team ownership").

## First

- [ ] Review and merge `feat/safety-stop`: safety agent, stops in the database, workers halt (M2, M3, M4)
- [ ] Require one approving review before merging into `dev` (all)
- [ ] Add CI that runs the tests, with PostgreSQL and Mosquitto, and checks `export.py` output (M4)
- [ ] Answer the open questions in [scope.md](scope.md) (all)

## From the review

- [ ] Tie Ledger idempotency keys to their task and worker; reject a mismatch (M3)
- [ ] `renew_lease`: check expiry and state inside one transaction (M3)
- [ ] Make `export.py` output deterministic, so fixtures change only when the contract does (M4)
- [ ] Hazard detection that raises SAFETY_STOP by itself (M2)

## Dashboard and API

- [ ] Decide owner and stack (all)
- [ ] Read API over the database: orders, tasks, workers, stock, active stops (M3)
- [ ] Live view from MQTT, reading state from the API, since task messages expire after 30 s (M4)
- [ ] TypeScript types generated from `schemas/` (M4)
- [ ] Simulation controls through `SIM_COMMAND`, and safety stop and clear (M4)

## Not built yet (README, "Not implemented yet")

- [ ] Space-time movement reservations and deadlock detection; invariant 5 (M2)
- [ ] Agents as separate processes on a real-time clock with PostgreSQL (mode B) (all)
- [ ] Multi-line tasks (M1, M3)
- [ ] Broker security: passwords and ACLs (M4)
