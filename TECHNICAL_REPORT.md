# BIO-HIVE: Technical Report

A bio-inspired, multi-agent system for running a warehouse: zones decide locally, cooperate when they are
overloaded, and keep working when central parts fail.

> **Before submitting.** Items marked **[TO FILL]** need facts that are not in the repository (Round 1
> evidence, member names, AI tools used by others). Everything else comes from the code, the spec v2.0 and
> measured runs. The numbers in sections 04 and 05 were produced on branch `feat/movement-packing`, which
> adds movement coordination (08) and the packing stub (23); re-run `python section06.py --seeds 10` after it
> is merged and update them.

---

## 01 Problem and validation

### The one problem

**Picking work in a busy warehouse is assigned centrally and statically, so it breaks down exactly when
demand is uneven.** When one zone is hit by a spike while its neighbours are idle, orders queue in that zone,
pickers walk long routes, aisles congest, and a single planning system, if it fails, stops new work
everywhere.

### Who is affected

| Who | How |
| --- | --- |
| Pickers and robot operators | Idle time in quiet zones, overload and congestion in busy ones; long walks between far-apart tasks |
| Shift supervisors | Re-balance work by hand (radio, phone) when a zone falls behind; no explanation of why work went where it did |
| Customers and the business | Late orders in peaks; a central system outage halts the floor |

### Root causes

1. **One brain for every decision.** A central dispatcher sees all tasks but reacts on a fixed cycle and is a
   single point of failure.
2. **Zones do not cooperate.** Each zone's workers serve their own zone; lending a worker is a manual,
   supervisor-driven step.
3. **Signals without memory.** Congestion and overload are detected with raw thresholds, which flap on and off
   under noisy sensor readings and trigger needless re-planning.
4. **Assignment ignores the floor.** Straight-line distance and "nearest free worker" ignore queueing, aisle
   congestion and travel already planned.

### Evidence

- **[TO FILL] Evidence gathered since Round 1**: interviews, site visits, survey results or published data
  that confirm the problem and its size (for example, share of picking time spent walking, frequency of
  manual re-balancing, cost of a WMS outage). Name each source.
- **Evidence from our own simulator** (not evidence about real warehouses, see section 04): with the greedy
  "nearest free worker" rule, workers travel 28.3 m per unit picked under normal load and 35.7 m under stress;
  with cooperation switched off, the zone-C spike scenario loses 7 % of on-time orders (results/README.md).

---

## 02 Solution and architecture

### The diagram

```mermaid
flowchart TB
    subgraph Ops[Operator]
        D[Dashboard - React] <-->|REST + WebSocket| API[API - FastAPI]
    end
    API -->|orders, faults, safety stops| BUS
    GC[Global coordinator<br/>plans orders into tasks,<br/>arbitrates between zones] <--> BUS
    BUS{{Message bus<br/>MQTT 5 topics}}
    subgraph Zones[Zone agents A - D: local decisions]
        ZA[Zone A] <-->|advertise / bid / loan| ZC[Zone C]
        ZB[Zone B] <-->|advertise / bid / loan| ZD[Zone D]
    end
    BUS <--> Zones
    Zones -->|AWARD| RA
    RA[16 resource agents<br/>12 people, 4 robots<br/>routes, reservations, picks] -->|CONFIRM, progress| Zones
    SAF[Safety agent<br/>hard stops] --> BUS
    Zones -->|commands with compare-and-set| L[(Ledger<br/>SQLite or PostgreSQL:<br/>stock, tasks, workers)]
    RA -->|picks as facts| L
    GC --> L
```

### The core mechanism

Each of the four **zone agents** owns its zone's tasks and assigns them to its own workers by a **cost in
seconds**: travel time on the real route, queue time behind work already planned, congestion delay, handling
time, plus penalties for lateness, load, capability and battery. When the best local option is too slow, the
zone **advertises** the task; neighbouring zones **bid** with the same cost in seconds, and the winner lends a
worker (a contract net with holds, so one worker is never promised twice). Overload and congestion are
detected with **decaying pressure fields** with hysteresis and quorum, not raw thresholds. Workers book aisle
slots ahead (**space-time reservations**) and yield by a fixed safety order. Every change to stock or tasks
goes through the **Ledger** in one transaction with compare-and-set, so agents that disagree cannot double
book anything, and every decision is stored with its reasons.

### Why this technology fits

| Choice | Why |
| --- | --- |
| Agents per zone and per worker | Decisions are made where the information is; a failed part stops only itself |
| MQTT 5 topics | The standard for warehouse devices; retained messages give a recovering agent the current state |
| Ledger over PostgreSQL with compare-and-set | Decentralised agents need one authority for stock and ownership without a central lock |
| Cost in seconds | Bids from different zones are directly comparable and easy to explain to a supervisor |
| Deterministic simulator with seeds | Every claim can be reproduced and compared with baselines on identical data |

### Where a simpler method would do

We measured this rather than assuming it:

- **Under light, even load, cooperation adds nothing.** In random-load, BIO-HIVE without cooperation (B3) gives
  identical results: no zone is ever overloaded enough to advertise. A per-zone "cheapest worker" rule is enough.
- **With a global view and no failures, a central optimiser can win.** In the coordinator-failure scenario, the
  central Hungarian assignment (B2) finishes 3.6 % faster (72.6 s against 75.3 s, 30 seeds).
- **Congestion-aware routing does not pay off in our layout.** Routing around a congested aisle was slightly
  slower (43.6 → 42.7 s when switched off), because the detour costs more than waiting.
- **Routing itself is standard.** Shortest paths (Dijkstra on NetworkX) and assignment are classic algorithms;
  the bio-inspired part is how agents share load and signals, not how a path is found.

---

## 03 Nature lens

| Organism or system | Principle | Mapping to a concrete part of the design | Where the analogy breaks down |
| --- | --- | --- | --- |
| **Honeybee colony** (waggle dance, recruitment) | Foragers that find work advertise it; others are recruited in proportion to its value | A zone advertises a task it cannot serve well; neighbours bid with their cost in seconds; the best bid wins a worker loan (`contract_net.py`, `zone_agent.py`) | Bees recruit by imitation and noise; our bids are exact, scored and audited. A worker can be held by only one bid, which bees do not need. |
| **Octopus** (distributed nervous system) | Most control sits in the arms; the brain only coordinates | Each zone agent decides alone; the global coordinator plans orders and arbitrates between zones but never chooses a worker (`services.py`) | An octopus arm has no shared ledger. Our zones must agree on stock and ownership through one database, which is deliberately central. |
| **Quorum sensing / pheromones** | A signal acts only when enough independent evidence accumulates; it fades over time | Pressure fields per aisle and zone decay with time, rise with occupancy, delays and yields, switch on and off at different thresholds and need a quorum of evidence kinds (`signalling.py`) | Pheromones are physical and spread on their own; our fields are numbers each zone computes, so a zone that crashes stops "smelling". |
| **Social insects, division of labour** | Individuals take up a task when its stimulus passes their personal threshold | An idle worker self-selects low-priority work when its stimulus passes its threshold (`resource_agent.py`) | Thresholds are set and tuned by us, not evolved. Safety and eligibility are never part of the stimulus. |
| **Starling murmuration** | Each bird watches its 6–7 nearest neighbours; flow emerges | Each mover shares intent with its k = 7 nearest movers and matches speed in wide aisles (`movement.py`, `resource_agent.py`) | Starlings never stop; our movers must queue for narrow aisles, which is a hard safety rule (one mover at a time), not an emergent behaviour. |

**The analogy is a design guide, not a claim.** Safety rules, stock consistency and deadlock handling are
engineered, not bio-inspired, and we measure every mechanism against plain baselines (section 04).

---

## 04 Prototype and testing

### What we built

A working prototype for a four-zone demo warehouse with 16 resources (12 people, 4 robots):

- A shared contract package: 62 event types, task state machine, about 60 parameters with bounds.
- A Ledger over SQLite or PostgreSQL 16 that enforces every consistency rule.
- Zone agents, resource agents, global coordinator, safety agent, core services, packing and dispatch stub.
- A deterministic simulator with 19 scenarios and fault injection (crashes, message loss, database outage,
  blocked aisles, wrong stock records), an invariant monitor and KPIs.
- Three baselines: B1 greedy, B2 central optimiser (Hungarian, same cost), B3 BIO-HIVE without cooperation.
- A live dashboard (React) on a FastAPI server, with token sign-in for hosting.
- 274 automated Python tests (52 need PostgreSQL or the MQTT broker) and browser tests of the dashboard
  (Playwright) against the real API.

### How to run it

```bash
pip install -r requirements.txt
python -m pytest -q                            # all tests; PostgreSQL and MQTT tests skip without servers
python run_demo.py --scenario happy            # one order end to end
python section06.py --seeds 10                 # the tests below, written to results/section06.md
(cd dashboard && npm ci && npm run build) && uvicorn biohive_api.server:app --port 8000
```

`RUNNING.md` covers the full set-up, including PostgreSQL and Mosquitto with Docker Compose.

### Test results against a baseline

The core mechanism was tested in two scenarios. BIO-HIVE and the baselines receive **exactly the same orders
at the same times** (a test checks this). Baseline: B1 greedy, a central controller that gives each task to the
nearest free eligible worker. Mean ± 95 % confidence interval over 10 seeds; p is a two-sided Mann-Whitney U
test against B1. Full records: `results/section06.md`; checks: `tests/test_section06.py`.

| Scenario | Input | Metric | BIO-HIVE | B1 greedy | B2 optimiser | vs B1 |
| --- | --- | --- | --- | --- | --- | --- |
| 01 Normal | 30 orders, one every 6 s on average, 1–3 lines, 10 % URGENT | Order cycle time, mean | **74.3 ± 12.3 s** | 107.0 ± 23.1 s | 96.8 ± 14.5 s | −30.5 % (p = 0.021) |
| | | Travel per unit picked | **13.1 m** | 28.3 m | 24.9 m | −53.5 % (p < 0.001) |
| | | On-time rate | 0.990 | 0.993 | 0.993 | n.s. (p = 0.67) |
| 02 Stress | +30 % orders (39), aisle B-02 blocked 30–150 s, two wrong stock records | Order cycle time, mean | **109.4 ± 10.9 s** | 174.0 ± 18.1 s | 138.9 ± 14.9 s | −37.1 % (p < 0.001) |
| | | Order cycle time, p95 | **225.8 s** | 321.6 s | 266.9 s | −29.8 % (p = 0.002) |
| | | Travel per unit picked | **14.1 m** | 35.7 m | 25.1 m | −60.5 % (p < 0.001) |

In both scenarios, every controller completed every order with **zero invariant violations** and zero
message contract errors. Under stress, every wrong stock record was found by a picker and corrected in the
Ledger, and no mover passed through the blocked aisle.

Mechanism by mechanism (ablations, 30 seeds, `results/README.md`, measured before movement coordination was
added): switching off batching raises the spike's order time from 59.8 to 63.8 s; switching off cooperation
drops the spike's on-time rate from 1.0 to 0.93; replacing pressure fields with plain thresholds raises
congestion activations under noisy sensors from 1.7 to 129 per run.

### Honest limitations

- **A simulated toy warehouse.** 4 zones, 16 resources, handling times of 20 s ± 20 %. The numbers compare
  mechanisms on the same data; they are not evidence about real sites.
- **Safety costs speed.** One mover at a time in a narrow aisle (a hard rule) raised mean order time in every
  scenario, for example random-load from 52 to 79 s. In the workload spike, BIO-HIVE is now slower than B3
  without cooperation on mean time (86.1 s against 81.5 s), because loaned workers queue for the same narrow
  aisle (`docs/decisions.md`).
- **On-time rate barely separates the controllers** in these profiles: all are close to 1.
- **One process.** All agents run in one process on a simulated clock (mode A). Separate processes on a
  real-time clock (mode B) are not built; MQTT itself is tested against a real broker.
- **Not built:** hazard sensors that raise a safety stop by themselves, multi-line tasks, replenishment,
  real packing beyond the stub, broker passwords and ACLs, per-person dashboard accounts.
- **The baselines are simple on purpose.** A smarter central heuristic would narrow the gap.

---

## 05 Feasibility and impact

### KPIs

Baselines are measured in our simulator against B1 greedy (normal profile, 10 seeds). Targets are our
proposal for a pilot, set below what the prototype reached, and are assumptions until tested on a real site.

| KPI | Baseline | Target | Assumption |
| --- | --- | --- | --- |
| Travel per unit picked | 28.3 m (B1 greedy) | −40 % (prototype: −53 %) | Picking time is dominated by walking, as in typical person-to-goods sites; our layout is small, so real savings may be lower |
| Order cycle time, mean | 107 s (B1 greedy) | −25 % (prototype: −30 %, −37 % under +30 % load) | Order arrival and handling times resemble our profile; real handling time varies more than ±20 % |
| Work completed during a central-system outage (resilience R) | Spec target ≥ 95 % | ≥ 95 % (prototype: 100 % over 10 seeds) | Zones own their tasks before the outage. In our scenario the baselines' own controller is not crashed, so they also score 100 %; this KPI still needs a fair comparison |
| Invariant violations (double booking, negative stock, two movers in one narrow aisle) | Not measured for the baselines on a real site | 0 | Every change goes through the Ledger; the monitor checks every tick |

### Five-model snapshot

**[TO CONFIRM]** against the brief's definition of the five models. Draft:

| Model | Snapshot |
| --- | --- |
| Value | Fewer walking metres and faster orders in peaks; work continues when the central system fails; every decision explained |
| Customer | Mid-size warehouses with several picking zones, mixed people and robots, and uneven demand (e-commerce, spare parts) |
| Delivery | Software layer beside the existing WMS: reads orders and stock, sends work to handhelds and robots over MQTT; pilot in one site with 2–4 zones |
| Cost | Integration with the WMS and handhelds, a broker and PostgreSQL server, site layout data; no new hardware for people-based picking |
| Revenue | **[TO FILL]** for example a subscription per site or per zone, with a paid pilot |

---

## 06 Disclosures and references

### Datasets

No external datasets. The warehouse (layout, 8 SKUs, stock, 16 resources) is synthetic and defined in
`seed.py`. Orders are generated from fixed random seeds by the simulator. **[TO FILL]** if Round 1 evidence
used any public dataset or report, list it here.

### Libraries and tools

| Area | Used |
| --- | --- |
| Language and data models | Python 3.12, pydantic v2 |
| Graph, numerics, statistics | NetworkX, NumPy, SciPy (Hungarian assignment, Mann-Whitney U, t intervals) |
| Tuning | Optuna |
| Server | FastAPI, Uvicorn |
| Database | SQLite (Python standard library), PostgreSQL 16, psycopg 3 |
| Messaging | Eclipse Mosquitto 2 (MQTT 5), paho-mqtt |
| Tests | pytest, Hypothesis, Playwright |
| Dashboard | React 19, Vite, TypeScript, Tailwind CSS, Radix UI and shadcn, TanStack Query and Table, three.js with React Three Fiber and drei, lucide-react, sonner |
| Deployment | Docker, Docker Compose, Caddy (HTTPS) |

### APIs

No external or paid APIs. The only API is our own (`biohive_api/`).

### AI tools

| Tool | Used for |
| --- | --- |
| Claude Code (Anthropic) | Writing and reviewing code, tests and documentation, including movement coordination, the packing stub, the Section 06 tests and this report's draft. All output was reviewed and tested by the team. |
| **[TO FILL]** | Any other AI tool each member used, and for what |

### Team roles

From the spec's team split (section 18.3). **[TO FILL]** names.

| Member | Role | Main components |
| --- | --- | --- |
| Lalinda Ravishan | Agent intelligence lead | Agent runtime, zone agent, signalling, allocation, learning and tuning |
| Viman Fernando | Simulation, movement and safety | Layout, movement, safety, simulator, resource agents, baselines |
| Chamudu Hansana | Backend, data and orders | Inventory, orders, workers, coordinator, Ledger, fulfilment, database, API, packing |
| Warusha Shamalka | Communication, dashboard and evaluation | Messaging, dashboard, failure recovery, configuration, security, analytics |

### Privacy note

The prototype processes no personal data: workers and robots are simulated (W1–W12, R1–R4) and orders are
synthetic. A real deployment would track the location and pace of named people, which is personal data. It
would need a lawful basis and consultation with staff and their representatives; data limited to what
allocation needs (current position and status, not continuous history); short retention; access limited to
supervisors by role; and decision records used to explain work allocation, not to rate individuals. The
repository is public and holds no secrets: dashboard tokens and database passwords are supplied at deploy time.


