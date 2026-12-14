# How to run BioHive

A step-by-step guide to running BIO-HIVE v2.0 on your own machine: the simulator demos, the evaluation,
the tests, and the operator dashboard. For what the project is, see [README.md](README.md).

## 1. What you need

| Tool | Version | Needed for |
| --- | --- | --- |
| Python | 3.12 or newer (CI uses 3.14) | Everything |
| Node.js and npm | 24 or newer | The dashboard only |
| Docker | Any recent version | Optional: PostgreSQL and MQTT tests, hosting |
| Git | Any | Getting the code |

Run every command below from the repository root (the folder that holds `run_demo.py`) unless a step says otherwise.

## 2. Set up Python

Create a virtual environment and install the dependencies.

**Windows (PowerShell)**

```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
```

If PowerShell refuses to run the activation script, run
`Set-ExecutionPolicy -Scope CurrentUser RemoteSigned` once and try again.

**macOS / Linux / Git Bash**

```bash
python -m venv .venv
source .venv/bin/activate          # Git Bash on Windows: source .venv/Scripts/activate
pip install -r requirements.txt
```

`requirements.txt` includes `requirements-server.txt`, so it installs both the simulator and the API
(FastAPI, uvicorn) as well as the test tools. Install it in full: if you skip it, the API tests fail with
`ModuleNotFoundError: No module named 'fastapi'`.

## 3. Run a demo

The simulator runs entirely in memory, with no database or broker to set up.

```bash
python run_demo.py                     # order ORD-1024 picked through zones A, C and D
python run_demo.py --list              # list every scenario
python run_demo.py --scenario workload-spike --decisions   # contract net, with every decision explained
python run_demo.py --scenario zone-failure --verbose       # a zone crashes and recovers
```

Options:

| Option | Meaning |
| --- | --- |
| `--scenario <name>` | One of the 19 scenarios, for example `happy`, `workload-spike`, `zone-failure`, `safety-stop`, `message-loss`, `database-down` |
| `--controller <name>` | `BIOHIVE` (default), or a baseline: `B1_GREEDY`, `B2_OPTIMIZER`, `B3_NO_COOP` |
| `--seed <n>` | Random seed. The same seed always gives the same run |
| `--verbose` | Print the full timeline |
| `--decisions` | Print each agent decision with its reasons |

A good run ends with:

```text
Orders: {'ORD-1024': 'READY_FOR_DISPATCH'}
Invariant violations: none
Contract errors on the bus: none
```

## 4. Run the dashboard

The dashboard is a React app served by a FastAPI server that drives the simulation in real time.

**Option A: built dashboard, one server (simplest)**

```bash
cd dashboard
npm ci
npm run build          # writes dashboard/dist
cd ..
uvicorn biohive_api.server:app --port 8000
```

Open http://localhost:8000. Build the dashboard **before** starting the API: the server looks for
`dashboard/dist` only once, when it starts.

**Option B: development, with hot reload**

Use two terminals.

```bash
# terminal 1, at the repository root
uvicorn biohive_api.server:app --port 8000
```

```bash
# terminal 2
cd dashboard
npm install
npm run dev            # http://localhost:5173; /api and the WebSocket go to port 8000
```

Open http://localhost:5173.

Locally there is no sign-in, and the server answers only this machine. From the dashboard you can submit
orders, pause, step, change speed, reset, inject faults, send safety stops, and switch between the 2D and 3D
floor views. See [dashboard/README.md](dashboard/README.md) for details.

## 5. Run the tests

```bash
python -m pytest -q
```

The tests that need PostgreSQL or an MQTT broker are skipped when those servers are not running. That is
expected.

### All tests, with PostgreSQL and MQTT

Start PostgreSQL 16 and Mosquitto with Docker, then point the tests at them.

```bash
docker compose up -d
```

**Windows (PowerShell)**

```powershell
$env:BIOHIVE_PG_URL = "postgresql://biohive:biohive@localhost:5432/biohive"
$env:BIOHIVE_MQTT = "localhost:1883"
python -m pytest -q
```

**macOS / Linux / Git Bash**

```bash
BIOHIVE_PG_URL=postgresql://biohive:biohive@localhost:5432/biohive \
BIOHIVE_MQTT=localhost:1883 python -m pytest -q
```

The MQTT tests alone (`tests/test_mqtt.py`) take about 3.5 minutes. Stop the servers with `docker compose down`.

### Dashboard browser tests

```bash
cd dashboard
npm ci
npx playwright install chromium        # once
BIOHIVE_PYTHON=python npm run test:e2e # PowerShell: $env:BIOHIVE_PYTHON = "python"; npm run test:e2e
```

These build the dashboard, start the real API on port 8010 with test tokens, and run the Playwright tests.
`BIOHIVE_PYTHON` must be the Python that has `requirements.txt` installed (your activated virtual environment).

Other dashboard checks: `npm run lint`, and `npm run gen:types` after the schemas change.

## 6. Evaluation and tuning

These compare BIO-HIVE with the central baselines. They can take a long time.

```bash
python run_eval.py --seeds 10              # BIO-HIVE vs B1 / B2 / B3, mean +/- 95 % CI
python run_eval.py --ablations --jobs 8    # one mechanism switched off at a time
python run_eval.py --profile tuned-v1      # use config/profiles/tuned-v1.json
python tune.py --trials 60 --jobs 8        # Optuna tuning; writes config/profiles/tuned-v1.json (resumable)
bash results/run_member1_eval.sh           # regenerate the saved tables in results/ (about 1 hour on 8 cores)
```

Use `--jobs` with no more than your number of CPU cores. Read [results/README.md](results/README.md) before
drawing conclusions from the numbers: this is a toy warehouse, not evidence about real ones.

## 7. Other tools

```bash
python seed.py --layout=loops     # demo warehouse with cross-aisles
python export.py                  # regenerate fixtures/, schemas/ and config/default.json
```

Run `python export.py` after any change to the contract (`biohive_contracts/`) or the configuration, and
commit what it produces. Never edit `fixtures/`, `schemas/` or `config/default.json` by hand; CI fails if they
differ from the output of `export.py`.

## 8. Host the dashboard for others

To let other machines in, the server needs tokens and HTTPS in front of it. The short version, on a server
with Docker and a domain name:

```bash
cp deploy/hosting/.env.example deploy/hosting/.env     # set BIOHIVE_DOMAIN and the tokens
docker compose -f deploy/hosting/compose.yml --env-file deploy/hosting/.env up -d --build
```

Make a token with `python -c "import secrets; print(secrets.token_urlsafe(32))"`. Never commit
`deploy/hosting/.env`. Read [docs/hosting.md](docs/hosting.md) first: it covers operator and viewer roles,
running behind your own proxy, and the limits (one process, nothing kept across restarts).

## 9. Troubleshooting

| Problem | Fix |
| --- | --- |
| `ModuleNotFoundError: No module named 'fastapi'` (or `pydantic`, `networkx`, ...) | Activate the virtual environment and run `pip install -r requirements.txt` |
| http://localhost:8000 shows the API but no dashboard | Run `npm run build` in `dashboard/`, then restart `uvicorn` |
| 403 when opening the dashboard from another machine | Expected in local mode. Use `localhost` on the same machine, or set tokens as in [docs/hosting.md](docs/hosting.md) |
| Server refuses to start with a token error | Each token must be at least 16 characters, and the operator and viewer tokens must differ |
| Port 8000 is already in use | Start on another port, for example `uvicorn biohive_api.server:app --port 8001`. The dev server (`npm run dev`) always forwards to 8000 |
| Many tests are skipped | Expected without PostgreSQL and MQTT; see "All tests, with PostgreSQL and MQTT" above |
| `docker compose up -d` fails on port 5432 or 1883 | Another PostgreSQL or MQTT broker is already running; stop it, or change the port in `docker-compose.yml` |
| Playwright cannot find a browser | Run `npx playwright install chromium` in `dashboard/` |

## Where to read next

| Need | File |
| --- | --- |
| What the project contains | [README.md](README.md) |
| How the system fits together | [docs/architecture.md](docs/architecture.md) |
| What is in and out of scope | [docs/scope.md](docs/scope.md) |
| The dashboard and its API | [dashboard/README.md](dashboard/README.md), `biohive_api/server.py` |
| Hosting | [docs/hosting.md](docs/hosting.md) |
| Rules for changing the code | [AGENTS.md](AGENTS.md) |
