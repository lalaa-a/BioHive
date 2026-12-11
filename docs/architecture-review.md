# Architecture review

Review of v2 as merged into `dev` by PR #4 (`4495cff`), 8 December 2026. Every result below was run,
not only read: 183 tests on SQLite, PostgreSQL 16 and Mosquitto, all 18 scenarios, and direct
edge-case probes of the Ledger.

## Verdict

No finding corrupts stock or tasks: the Ledger's rules held in every test, scenario and probe. The
open problems are a missing safety feature, hardening the API and dashboard will need, and process.

## Findings

| No. | Severity | Problem | Evidence | Status |
| --- | --- | --- | --- | --- |
| V1 | High | No agent publishes or obeys `SAFETY_STOP`. All stops shared one retained topic, `biohive/safety`, so a second stop or a clear replaced the first; a stop expired after 1 hour | Only tests called `hold_for_safety`; README listed the Safety Layer as not built | Fixed in `feat/safety-stop` (pending review) |
| V2 | High | Repo guides for AI agents described v1 | `AGENTS.md`, skills and `docs/` pointed to `contracts_data_models/` and `toy_simulator` | Fixed in `docs/v2-guides` |
| V3 | Medium | Two contract packages named `biohive_contracts` | v1 remained in `contracts_data_models/` beside v2 | Fixed in `docs/v2-guides` (folder removed; git history keeps it) |
| V4 | Medium | PR #4 merged without review | 17,884 lines added, no reviews | Open: require one review on `dev` |
| V5 | Low | Idempotency keys are not tied to a task or worker | Reusing a key on another task returns the first result and changes nothing. Agents build unique keys (`<worker>-<task>-<reservation>`), so only a future API is exposed | Fixed in `fix/ledger-hardening` (D27) |
| V6 | Low | `renew_lease` revives an expired lease and runs outside a transaction | A lease that ended at 31 s was renewed at 131 s. Harmless in one process; a race in mode B | Fixed in `fix/ledger-hardening` (D28) |
| V7 | Low | `TASK_COMPLETED` and `TASK_FAILED` expire after 30 s | The simulator settles orders from the database, so no stall; a late dashboard misses them | Open: the dashboard must read the database |
| V8 | Low | Committed `config/default.json` lacked two parameters | `export.py` added `field_yield_gain` and `stock_belief_half_life_s` | Fixed in `feat/safety-stop` |
| V9 | Low | `export.py` rewrites every harvested fixture with new ids and times | 62 fixtures change on every run | Fixed in `fix/ledger-hardening`; CI now checks fixtures |

## The v1 critical findings in v2

The v1 review (C1 to C8) found these in the old toy simulator, fixed there in `61290b9`. v2 replaced
that code; this is how v2 handles each:

| v1 finding | v2 |
| --- | --- |
| C1 tasks known only from one message | Zone agents read their tasks from the Ledger every tick |
| C2 dead worker kept its task | Leases expire and tasks are reassigned with tote recovery |
| C3 anyone could complete a task | The Ledger accepts picks only from the assigned worker; only the owner zone completes. Sender identity on the bus is not checked (needs broker security) |
| C4 failed orders kept stock | Failing or cancelling releases stock; picked units get return tasks |
| C5 completion messages expired | Order completion is checked from the database |
| C6 reservations written in steps | One transaction per command |
| C7 safety stop ignored | See V1 |
| C8 picked stock could be resold | Stock moves rack to tote to staging; available stock cannot rise after a pick |

## Limits of the safety stop in `feat/safety-stop`

- A SAFETY_STOP that never reaches the safety agent (lost while it is running) is not written to the
  database. Workers that heard it halt; nothing else is blocked. On a real broker QoS 1 redelivers it.
- A ZONE stop halts workers in the zone and blocks its work, but does not close the zone's aisles to
  routing; a worker passing through halts when it enters. An AISLE stop does close the aisle.
- Stops come only from an operator; no sensor raises one.
