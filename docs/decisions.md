# Design decisions

Recorded from the code and READMEs on `dev`. D1 to D20 were made for v1; v2 kept or replaced them as marked. "Reason" states what those sources give or what follows
directly from the code. Add new decisions at the end; mark replaced ones instead of deleting them.

| No. | Decision | Reason | Consequence |
| --- | --- | --- | --- |
| D1 | One shared contract package | Nobody retypes a state, topic or field name | Contract changes affect everyone |
| D2 | Components communicate only by messages and the database | Parts can be built and replaced independently | Both interfaces must stay stable |
| D3 | The database is the authority for stock and task ownership | Messages and caches are copies and can be stale | Agents re-read after losing a write |
| D4 | Compare-and-set on a `version` column | Decentralised agents avoid conflicts without a central lock | Callers must handle "0 rows changed" |
| D5 | Safety-critical invariants live in database constraints | A bug in one agent cannot break them | Enum changes may need schema changes |
| D6 | Pydantic models reject unknown fields | Typos fail at once | Adding a field is a coordinated change |
| D7 | Messages carry ids and expiry | Stale or repeated messages are ignored | Handlers must be idempotent |
| D8 | Worker and signal topics end in a key (v1.1) | MQTT retains one message per topic | Publishers use `route()` or pass a key |
| D9 | `FAILED` is reachable from every non-final state (v1.1) | A task whose leases kept expiring could never fail | |
| D10 | Rack ids are `<aisle>-R<nn>`; the aisle is the routing node | The plan used two schemes | One id format everywhere |
| D11 | SQLite now, PostgreSQL later | Runs without a server | Keep SQL portable. **v2: done**, one `schema.sql` runs on both, tested on PostgreSQL 16 |
| D12 | Simulated clock and in-memory bus | Runs are fast and repeatable without a broker | **v2:** all times are sim seconds in the contract; a real MQTT 5 bus exists and is tested |
| D13 | Safety rules are hard constraints, not score weights | Tuning must not trade away safety | |
| D14 | Weights and thresholds live in the `config` table | They are starting values to tune by experiment | |
| D15 | The database drives recovery; messages are hints | A lost message or restart must not strand work | Components poll or reconcile |
| D16 | Every owned task has a lease, renewed by worker status (**v2: renewed explicitly by `renew_lease`**) | Silent failure must be detected | Long tasks need a live heartbeat |
| D17 | Only the live assignment holder can complete a task, and repeats until answered | Completions must be neither forged by accident nor lost | Handlers answer repeats |
| D18 | Stock and orders are settled from the task table, once per task (**replaced by D21**) | Counting survives restarts and redelivery | Orders update one tick after completion |
| D19 | A failed or cancelled order stops tasks not yet being picked; picks under way finish | Avoid abandoning goods mid-pick | Needs a return-to-stock flow |
| D20 | A safety stop pauses leases without a new task state (**replaced by D25**) | Smallest change to the v1 contract | |

| D21 | All shared state changes through the Ledger API, one transaction per command | One place enforces every consistency rule | Agents never write tables; each command raises `Conflict` or `Rejected` |
| D22 | Only the owner zone changes its task; resources confirm their own picks and leases (rule 11) | One writer per task removes most races | Resources report, owners decide |
| D23 | Allocation cost is in seconds from one shared formula | Bids from different zones become comparable | Every term needs a time estimate |
| D24 | Contract net with worker holds before bidding | A worker cannot be promised to two zones | Holds expire after the bid window |
| D25 | A safety stop puts leased tasks `ON_HOLD` with the lease paused, and stops live in the database | Stops must survive lost messages and restarts, and block reservations as a hard constraint | `safety_stops` table; one retained topic per target (`feat/safety-stop`) |
| D26 | Agents run on a simulated clock and every run is seeded | Evaluations must be repeatable | Only the MQTT runs are non-deterministic |
| D27 | An idempotency key is bound to the command, task and worker it was first used for | A reused key used to return another command's result and silently change nothing | `ledger_commands` gains `task_id` and `worker_id`; a mismatch raises `Rejected("KEY_REUSED")` |
| D28 | A lease that has run out is not renewed, even before `expire_leases` processes it | Expiry must mean the same thing to every agent; a late renewal could revive a task already being reassigned | `renew_lease` checks state, assignee and lease in one conditional update inside a transaction |
| D29 | Movers reserve an aisle in the database before entering it; the Ledger records waits and finds cycles of waits | Invariant 5 must hold when agents run as separate processes (mode B), so the authority is the database, not local sensing. A slot row is locked first, so concurrent reservers serialise on PostgreSQL too | `movement_slots`, `movement_reservations`, `movement_waits`; reservations last `slot_hold_s` and are renewed, so a crashed mover's slot lapses. The mover with the highest id in a cycle steps aside. A narrow aisle takes 2 (one at its passing node): with 1, p95 order time more than doubled in random-load. On by default; `movement_reservations = false` for ablations |

D15 to D20 were chosen while fixing the v1 review. D21 to D26 describe v2 as merged in PR #4 and the
safety stop proposed in `feat/safety-stop`; they await team agreement. D27 and D28 come from the v2 review's
Ledger findings and also await agreement.

## Template

**D<n>: title.** Date, who decided. Context. Decision. Alternatives considered. Consequences.
