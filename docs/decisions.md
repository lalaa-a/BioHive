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
| D29 | The movement reservation table (holds, bookings, waits, pockets) is floor state in the simulator (`movement.Traffic`), not Ledger state | Slots change every tick; a transaction per step would dominate the run, and the spec puts movement in the resource agents, not the database | Invariant 5 is checked on that table. Mode B needs it shared on the bus or in the database |
| D30 | One mover at a time in a narrow aisle (`narrow_aisle_capacity` 1, never tunable), held for the whole stay: in, pick, out | Spec 08: narrow aisles are reserved as a whole for the passing time; it is a safety rule (D13) | Picks in narrow aisles queue. Mean order time rises; see the KPI note below |
| D31 | Packing and dispatch are a stub driven from the database: `pack_stations` stations, fixed `pack_time_s`, quantity check against staging, `LBL-<order>` label, dispatch `dispatch_after_s` after packing | Spec 23 allows a stub; each step is a guarded Ledger transaction, so restarts and lost messages lose nothing | Order time (`ready_sim`) now includes packing. `pack_time_s` 0 gives the old timing |

D15 to D20 were chosen while fixing the v1 review. D21 to D26 describe v2 as merged in PR #4 and the
safety stop proposed in `feat/safety-stop`; they await team agreement. D27 and D28 come from the v2 review's
Ledger findings and also await agreement. D29 to D31 come with movement (08) and packing (23), and also await
agreement.

**KPI effect of D30 and D31** (mean of seeds 1 to 3, BIO-HIVE controller, mean order time in seconds, `dev`
against this change). With `narrow_aisle_capacity` 10 and `pack_time_s` 0 the new code gives the old numbers
within 1 s, so the shift comes from the two rules, not from the movement code. BIO-HIVE stays ahead of B1 and
B2 in workload-spike (86.1 s against 95.6 and 95.3) and random-load (79.0 against 116.0 and 106.4). It no
longer beats B3 (no cooperation) on mean order time in workload-spike: 86.1 s against 81.5 s, where `dev` had
59.4 against 67.3. Loaned workers now queue for zone C's narrow aisle C-04, so lending them helps less. On-time
rates in workload-spike are 0.89 against 0.93. `test_cooperation_beats_no_cooperation_in_a_spike` still passes,
but it runs seed 4 only; on seeds 1 to 3 B3 is faster. Whether the RQ1 claim holds needs `run_eval.py` again.

| Scenario | dev | this change | narrow capacity 2 (not the default) |
| --- | --- | --- | --- |
| happy | 35.0 | 45.0 | 45.0 |
| workload-spike | 59.4 | 86.1 | 79.7 |
| random-load | 52.1 | 79.0 | 66.1 |
| predictable-wave | 76.1 | 168.3 | 110.0 |
| congestion (forces C-04 full) | 45.0 | 143.3 | 86.3 |

In workload-spike zone C no longer reaches the point where it asks for assistance, so ASSISTANCE_REQUEST and
ASSISTANCE_OFFER fixtures are hand-written again; loans through the contract net still happen. Predicted
finish times stay within about 4 s in wide aisles; in narrow aisles they are off by about 30 s, because the
wait at the gate depends on who arrives later and on the yield order. The ETA overhead is learned separately
for narrow-aisle tasks. `results/` still holds the numbers from before this change.

## Template

**D<n>: title.** Date, who decided. Context. Decision. Alternatives considered. Consequences.
