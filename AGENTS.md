# Instructions for AI agents

BioHive (BIO-HIVE v2.0) is an agentic logistics orchestration system for a four-zone demo warehouse
with 16 resources (12 people, 4 robots). The repository holds the shared contract, the Ledger over
SQLite or PostgreSQL, the reference agents, a deterministic simulator, and an evaluation against
central baselines. An operator dashboard (`dashboard/`, React) runs on a live API (`biohive_api/`, FastAPI)
that drives the simulator in real time, and can be hosted behind token sign-in and HTTPS.

## Read first

| Need | File |
| --- | --- |
| What the repo contains and how to run it | `README.md` |
| How the system fits together | `docs/architecture.md` |
| What is and is not part of the project | `docs/scope.md` |
| Why it is built this way | `docs/decisions.md`, `docs/member1_decisions.md` |
| What to work on | `docs/tasks.md` |
| Known problems | `docs/architecture-review.md` |
| The dashboard and its API | `dashboard/README.md`, `biohive_api/server.py` |
| Hosting the dashboard | `docs/hosting.md` |
| v1 to v2 changes | `MIGRATION_v1_to_v2.md` |

## Commands

Run from the repository root, in a virtual environment:

```bash
pip install -r requirements.txt
python -m pytest -q                         # must pass; Postgres and MQTT tests skip without servers
python run_demo.py --list                   # every scenario; run one with --scenario <name>
python export.py                            # after any contract or config change
docker compose up -d                        # PostgreSQL 16 and Mosquitto for the skipped tests:
BIOHIVE_PG_URL=postgresql://biohive:biohive@localhost:5432/biohive BIOHIVE_MQTT=localhost:1883 python -m pytest -q
(cd dashboard && npm ci && npm run build)   # then: uvicorn biohive_api.server:app --port 8000
(cd dashboard && BIOHIVE_PYTHON=python npm run test:e2e)   # browser tests against the real API
```

## Rules

1. Import names, message shapes, topics and config keys from `biohive_contracts`. Never retype them.
2. Components do not call each other. They exchange messages and use the Ledger.
3. The database is the authority for stock, tasks and workers. Change shared state only through a
   `biohive_core.ledger.Ledger` command; never write those tables directly.
4. Only the owner zone changes its task. A resource agent only confirms its own picks and renews its
   own lease (rule 11).
5. A Ledger command raises `Conflict` when it lost a race and `Rejected` when it broke a rule. Re-read
   and decide again; never retry blindly.
6. Handlers must be idempotent. Expired and duplicate messages are dropped by the runtime.
7. Safety rules and eligibility are hard constraints, never score weights or tunable parameters.
8. Use the simulated clock (`self.clock.now()`), never wall time. Runs must stay deterministic per seed.
9. Do not edit `fixtures/`, `schemas/` or `config/default.json` by hand; `export.py` generates them.
   Its output is deterministic, and CI fails if the committed files differ from it: run it and commit the result.
10. Do not change a contract without telling the team. Bump `SCHEMA_VERSION` for breaking changes.

## Git

- Branch from `dev` and merge back by pull request with at least one review.
- The repository is public. Never commit secrets or private documents.

## Skills

Step-by-step guides live in `.claude/skills/`. Tools that do not load skills automatically should
read the relevant `SKILL.md` before starting.

| Skill | Use it when |
| --- | --- |
| `biohive-orientation` | Starting work in this repo |
| `biohive-contract-change` | Adding or changing events, payloads, topics, task states, config keys or tables |
| `biohive-simulator-agent` | Adding or changing an agent, a Ledger command or a scenario |
