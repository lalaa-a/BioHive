# Tasks

Proposed from the review of v2 (`docs/architecture-review.md`); the team has not agreed priorities.
Owners follow the table in `README.md` ("Team ownership"). Updated 9 December 2026, with `dev` at `78b71e4`.

## First

- [x] Review and merge `feat/safety-stop`: safety agent, stops in the database, workers halt (M2, M3, M4). PR #8
- [ ] Require one approving review before merging into `dev` (all)
- [ ] Make the CI checks required for merging into `dev`; it is a GitHub branch setting (all)
- [x] Add CI that runs the tests with PostgreSQL and Mosquitto, and checks `export.py` output (M4). PR #10. CI
  checks `schemas/` and `config/`; it cannot check `fixtures/` until their output is deterministic (below)
- [ ] Answer the open questions in [scope.md](scope.md) (all)

## From the review

- [ ] Tie Ledger idempotency keys to their task and worker; reject a mismatch (M3)
- [ ] `renew_lease`: check expiry and state inside one transaction (M3)
- [ ] Make `export.py` output deterministic, so fixtures change only when the contract does; then add
  `fixtures/` to the CI check (M4)
- [ ] Hazard detection that raises SAFETY_STOP by itself (M2)

## Dashboard and API

Built in PR #10 and PR #12: FastAPI in `biohive_api/`, React in `dashboard/`. See `dashboard/README.md` and
[hosting.md](hosting.md).

- [ ] Decide the owner (all). The stack is chosen: FastAPI, React, shadcn/ui, TanStack
- [x] Read API over the database: orders, tasks, workers, zones, aisles, active stops, decisions, KPIs (M3)
- [ ] Stock per rack location in the API; it reports available stock per SKU only (M3)
- [x] Live view: the API forwards the bus over a WebSocket and the dashboard reads state from the database,
  since task messages expire after 30 s (M4)
- [ ] The same live view from MQTT once agents run as separate processes (mode B) (M4)
- [x] TypeScript types generated from `schemas/` (M4)
- [x] Simulation controls through `SIM_COMMAND`, and safety stop and clear (M4)
- [x] Browser tests (Playwright) and CI for the dashboard (M4)
- [x] Hosting: operator and viewer tokens with a sign-in screen, Docker image, HTTPS through Caddy (M4)
- [ ] Decide where to host it and who holds the operator token (all)
- [ ] Per-person accounts, if the team needs actions recorded by name: a sign-on proxy in front, or users in
  the app (M4)

## Not built yet (README, "Not implemented yet")

- [ ] Space-time movement reservations and deadlock detection; invariant 5 (M2)
- [ ] Agents as separate processes on a real-time clock with PostgreSQL (mode B) (all)
- [ ] Multi-line tasks (M1, M3)
- [ ] Broker security: passwords and ACLs (M4)
