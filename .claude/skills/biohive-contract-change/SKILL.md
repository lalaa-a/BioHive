---
name: biohive-contract-change
description: Change the BioHive data contract safely. Use when adding or changing an event, payload field, MQTT topic, task state, enum value, config key or database table.
---

# Changing the contract

Every team member and agent depends on `biohive_contracts/`, `schema.sql` and `config/`. Tell the
user what will break before editing. Bump `SCHEMA_VERSION` in `biohive_contracts/envelope.py` for a
breaking message change, and add a row to `MIGRATION_v1_to_v2.md` (or its successor).

## New event

1. `biohive_contracts/enums.py`: add it to `Event`.
2. `biohive_contracts/models.py`: add or reuse a payload model; add it to `PAYLOAD_MODELS`.
3. `biohive_contracts/topics.py`: route it through `_ZONE_LEAF`, `_RESOURCE_LEAF`, `_FIXED` or
   `SIGNAL_EVENTS` (add it to `ADDRESSED` if the sender names the target zone). Set `QOS0`, `RETAINED`
   and `TTL_S` if the defaults (QoS 1, not retained, 30 s) are wrong. Every retained event needs a key
   in its topic, or two subjects overwrite each other's retained message.
4. `export.py`: if no scenario sends it, add an example to `HAND_WRITTEN`.

## New or changed task state

1. `TaskState` in `enums.py`.
2. `TRANSITIONS`, and `LEASED_STATES`, `WAITING_STATES` or `REASSIGNMENTS` if relevant, in
   `state_machine.py`. `tests/test_contracts.py` pins the number of legal arrows; update it deliberately.
3. The `CHECK` list on `tasks.state` in `schema.sql`.
4. Every Ledger command that filters on state, and `biohive_sim/invariants.py`.

## Config key

Add a `Param` to `PARAMS` in `biohive_contracts/config.py` with its default, bounds and whether it is
tunable. Safety and eligibility keys are never tunable (a test enforces it).

## Table

Edit `schema.sql` once for both databases: use `DOUBLE PRECISION`, `TEXT` and `?` placeholders, no
SQLite-only syntax. Several `CHECK` constraints repeat enum values; update both together. Add Ledger
methods for writes.

## Verify

```bash
python export.py
python -m pytest -q
python run_demo.py --scenario happy
docker compose up -d && BIOHIVE_PG_URL=postgresql://biohive:biohive@localhost:5432/biohive \
  BIOHIVE_MQTT=localhost:1883 python -m pytest -q
git status --short     # export.py is deterministic: commit every file it changed or added, with the code (CI checks)
```

Update `biohive_contracts/README.md` and `how_it_works.md` if counts, topics or rules changed.
Record the decision in `docs/decisions.md`.
