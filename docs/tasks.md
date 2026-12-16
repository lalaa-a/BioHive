# Tasks

Proposed from the review of v2 (`docs/architecture-review.md`); the team has not agreed priorities.
Owners follow the table in `README.md` ("Team ownership"). Updated 9 December 2026, with `dev` at `78b71e4`.

## First

- [x] Review and merge `feat/safety-stop`: safety agent, stops in the database, workers halt (M2, M3, M4). PR #8
- [ ] Require one approving review before merging into `dev` (all)
- [ ] Make the CI checks required for merging into `dev`; it is a GitHub branch setting (all)
- [x] Add CI that runs the tests with PostgreSQL and Mosquitto, and checks `export.py` output (M4). PR #10. CI
  checks `schemas/`, `config/` and `fixtures/`
- [ ] Answer the open questions in [scope.md](scope.md) (all)

## From the review

- [x] Tie Ledger idempotency keys to their task and worker; reject a mismatch (M3)
- [x] `renew_lease`: check expiry and state inside one transaction (M3)
- [x] Make `export.py` output deterministic, so fixtures change only when the contract, the scenarios or the
  simulator's behaviour do; then add `fixtures/` to the CI check (M4)
- [ ] Hazard detection that raises SAFETY_STOP by itself (M2)

## Dashboard and API

Built in PR #10 and PR #12: FastAPI in `biohive_api/`, React in `dashboard/`. See `dashboard/README.md` and
[hosting.md](hosting.md).

- [ ] Decide the owner (all). The stack is chosen: FastAPI, React, shadcn/ui, TanStack
- [x] Read API over the database: orders, tasks, workers, zones, aisles, active stops, decisions, KPIs (M3)
- [x] Stock per location in the API: `GET /api/stock`, filtered by `sku`, `zone` or `racks_only` (M3)
- [x] Live view: the API forwards the bus over a WebSocket and the dashboard reads state from the database,
  since task messages expire after 30 s (M4)
- [ ] The same live view from MQTT once agents run as separate processes (mode B) (M4)
- [x] TypeScript types generated from `schemas/` (M4)
- [x] Simulation controls through `SIM_COMMAND`, and safety stop and clear (M4)
- [x] Browser tests (Playwright) and CI for the dashboard (M4)
- [x] Hosting: operator and viewer tokens with a sign-in screen, Docker image, HTTPS through Caddy (M4)
- [x] Host it: an Azure for Students VM behind Caddy with HTTPS ([hosting-azure.md](hosting-azure.md)) (M4)
- [ ] Agree who holds the operator token; give graders and visitors the viewer token only (all)
- [ ] Per-person accounts, if the team needs actions recorded by name: a sign-on proxy in front, or users in
  the app (M4)

## Movement and packing

- [x] Space-time reservations, the narrow-aisle gate and yield order, deadlock detection with back-off,
  liveness (refresh, STOPPED), re-planning past the threshold, movement intents; invariant 5 (M2)
- [x] Packing and dispatch stub: stations, fixed packing time, verification and label, dispatch (M3)
- [ ] Agree the KPI shift from one mover per narrow aisle and the packing time; re-run `run_eval.py` and update
  `results/` (all). See `docs/decisions.md`
- [ ] Narrow-aisle ETA error stays around 30 s: the gate's wait depends on later arrivals (M1, M2)

## Not built yet (README, "Not implemented yet")

- [ ] Agents as separate processes on a real-time clock with PostgreSQL (mode B) (all)
- [ ] Multi-line tasks (M1, M3)
- [ ] Broker security: passwords and ACLs (M4)
