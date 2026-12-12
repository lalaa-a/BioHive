-- BIO-HIVE database schema, spec v2.0 §13.
-- Portable: the same file loads in SQLite (mode A tests) and PostgreSQL 16 (Docker, mode B).
-- The database is the AUTHORITY for stock, task ownership and worker commitments.
-- All times are SIM seconds (DOUBLE PRECISION). JSON is stored as TEXT.
--
-- Rules the database enforces itself (so a bug in one agent cannot break them):
--   * 0 <= reserved <= on_hand on every inventory row           (CHECK)
--   * one live reservation per task                             (partial unique index)
--   * one live task per worker                                  (partial unique index)   NEW v2
--   * one open bid hold per worker                              (partial unique index)   NEW v2
--   * one active loan per worker                                (partial unique index)   NEW v2
--   * one ledger command per idempotency key                    (primary key)            NEW v2
--   * legal enum values everywhere                              (CHECK ... IN)
--
-- ID conventions: zone A-D; aisle C-04 (also a routing node); rack C-02-R03; hub C-HUB;
-- packing PACK-01; staging STAGING-01; quarantine QUAR-01; tote TOTE-<worker>;
-- passing node C-04-P; task TASK-<n>; order ORD-<n>; worker W<n>, robot R<n>.

-- ---------------------------------------------------------------- layout (01)
CREATE TABLE IF NOT EXISTS zones (
    zone_id        TEXT PRIMARY KEY CHECK (zone_id IN ('A','B','C','D')),
    name           TEXT NOT NULL,
    neighbor_zones TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS locations (
    location_id  TEXT PRIMARY KEY,
    zone_id      TEXT NOT NULL REFERENCES zones(zone_id),
    type         TEXT NOT NULL CHECK (type IN ('ZONE_HUB','AISLE','RACK','SHELF','PACKING','DOCK','CHARGING',
                 'TOTE','STAGING','QUARANTINE','PASSING')),
    parent_id    TEXT REFERENCES locations(location_id),
    graph_node   TEXT NOT NULL,
    x            DOUBLE PRECISION NOT NULL DEFAULT 0,
    y            DOUBLE PRECISION NOT NULL DEFAULT 0,
    capacity     INTEGER NOT NULL DEFAULT 0,
    restricted   INTEGER NOT NULL DEFAULT 0 CHECK (restricted IN (0,1)),
    passing_node TEXT                                   -- narrow aisles: where to back off
);
CREATE INDEX IF NOT EXISTS ix_locations_zone ON locations(zone_id, type);

CREATE TABLE IF NOT EXISTS location_edges (
    from_node     TEXT NOT NULL,
    to_node       TEXT NOT NULL,
    distance_m    DOUBLE PRECISION NOT NULL CHECK (distance_m > 0),
    width_m       DOUBLE PRECISION NOT NULL DEFAULT 2.0,
    narrow        INTEGER NOT NULL DEFAULT 0 CHECK (narrow IN (0,1)),
    one_way       INTEGER NOT NULL DEFAULT 0 CHECK (one_way IN (0,1)),
    restricted    INTEGER NOT NULL DEFAULT 0 CHECK (restricted IN (0,1)),
    allowed_types TEXT NOT NULL DEFAULT 'HUMAN,AMR',
    PRIMARY KEY (from_node, to_node)
);

-- ------------------------------------------------------------- inventory (02)
CREATE TABLE IF NOT EXISTS products (
    sku          TEXT PRIMARY KEY,
    name         TEXT NOT NULL,
    weight_kg    DOUBLE PRECISION NOT NULL DEFAULT 1.0,
    sku_class    TEXT NOT NULL DEFAULT 'STD',           -- for handling-time learning
    reorder_min  INTEGER NOT NULL DEFAULT 10,
    handling     TEXT NOT NULL DEFAULT ''
);

-- v2: a pick MOVES stock from a rack to the worker's tote; available = on_hand - reserved.
-- (v1 kept a 'picked' column on the rack row, so available stock ROSE after a pick.)
CREATE TABLE IF NOT EXISTS inventory (
    sku         TEXT NOT NULL REFERENCES products(sku),
    location_id TEXT NOT NULL REFERENCES locations(location_id),
    on_hand     INTEGER NOT NULL,
    reserved    INTEGER NOT NULL DEFAULT 0,
    version     INTEGER NOT NULL DEFAULT 1,
    updated_sim DOUBLE PRECISION NOT NULL DEFAULT 0,
    PRIMARY KEY (sku, location_id),
    CHECK (on_hand >= 0 AND reserved >= 0 AND reserved <= on_hand)
);

-- v2: SKU-level soft reservation on order acceptance; bound to a location at planning.
CREATE TABLE IF NOT EXISTS sku_reservations (
    order_id  TEXT NOT NULL,
    sku       TEXT NOT NULL REFERENCES products(sku),
    qty_soft  INTEGER NOT NULL CHECK (qty_soft >= 0),
    status    TEXT NOT NULL CHECK (status IN ('SOFT','BOUND','RELEASED')),
    PRIMARY KEY (order_id, sku)
);

CREATE TABLE IF NOT EXISTS inventory_transactions (
    txn_id          TEXT PRIMARY KEY,
    txn_type        TEXT NOT NULL CHECK (txn_type IN ('RECEIVE','SOFT_RESERVE','BIND','RELEASE','PICK','MOVE',
                    'DISPATCH','RETURN','ADJUST','QUARANTINE')),
    sku             TEXT NOT NULL,
    location_id     TEXT,
    to_location     TEXT,
    quantity        INTEGER NOT NULL,
    order_id        TEXT,
    task_id         TEXT,
    actor           TEXT NOT NULL,
    sim_time        DOUBLE PRECISION NOT NULL,
    idempotency_key TEXT UNIQUE
);
CREATE INDEX IF NOT EXISTS ix_invtxn_sku ON inventory_transactions(sku, sim_time);

-- ---------------------------------------------------------------- orders (03)
CREATE TABLE IF NOT EXISTS orders (
    order_id       TEXT PRIMARY KEY,
    priority       TEXT NOT NULL CHECK (priority IN ('LOW','NORMAL','HIGH','URGENT')),
    status         TEXT NOT NULL CHECK (status IN ('RECEIVED','VALIDATED','RESERVED','PLANNED','PICKING',
                   'PARTIALLY_PICKED','CONSOLIDATING','PACKING','READY_FOR_DISPATCH','DISPATCHED',
                   'CANCELLED','FAILED','REJECTED')),
    arrival_sim    DOUBLE PRECISION NOT NULL,
    due_sim        DOUBLE PRECISION,
    first_pick_sim DOUBLE PRECISION,
    ready_sim      DOUBLE PRECISION,
    dispatched_sim DOUBLE PRECISION,
    reason         TEXT
);

CREATE TABLE IF NOT EXISTS order_items (
    order_id   TEXT NOT NULL REFERENCES orders(order_id),
    line       INTEGER NOT NULL,
    sku        TEXT NOT NULL REFERENCES products(sku),
    quantity   INTEGER NOT NULL CHECK (quantity > 0),
    picked_qty INTEGER NOT NULL DEFAULT 0 CHECK (picked_qty >= 0),
    PRIMARY KEY (order_id, line)
);

CREATE TABLE IF NOT EXISTS order_status_history (
    order_id TEXT NOT NULL REFERENCES orders(order_id),
    status   TEXT NOT NULL,
    sim_time DOUBLE PRECISION NOT NULL,
    reason   TEXT
);

-- ---------------------------------------------------------------- workers (04)
CREATE TABLE IF NOT EXISTS workers (
    worker_id     TEXT PRIMARY KEY,
    resource_type TEXT NOT NULL CHECK (resource_type IN ('HUMAN','AMR')),
    name          TEXT NOT NULL,
    home_zone     TEXT NOT NULL REFERENCES zones(zone_id),
    allowed_zones TEXT NOT NULL DEFAULT 'A,B,C,D',
    capabilities  TEXT NOT NULL,
    shift_start   TEXT NOT NULL DEFAULT '08:00',
    shift_end     TEXT NOT NULL DEFAULT '17:00',
    speed_mps     DOUBLE PRECISION NOT NULL DEFAULT 1.2
);

-- ONE row per worker. 'status', location and battery are reported by the Resource Agent (via 04);
-- 'active_task_id' is written only by the Ledger. version = compare-and-set on commitments.
CREATE TABLE IF NOT EXISTS worker_status (
    worker_id      TEXT PRIMARY KEY REFERENCES workers(worker_id),
    zone_id        TEXT NOT NULL REFERENCES zones(zone_id),
    status         TEXT NOT NULL CHECK (status IN ('AVAILABLE','ASSIGNED','IN_PROGRESS','PAUSED',
                   'BREAK','CHARGING','OFFLINE','UNAVAILABLE')),
    location_node  TEXT NOT NULL,
    load           DOUBLE PRECISION NOT NULL DEFAULT 0 CHECK (load >= 0 AND load <= 1),
    active_task_id TEXT,
    queued_task_id TEXT,                               -- look-ahead: one task queued behind the live one (07 A1)
    battery        DOUBLE PRECISION,
    last_seen_sim  DOUBLE PRECISION NOT NULL DEFAULT 0,
    version        INTEGER NOT NULL DEFAULT 1
);

-- v2: a worker can back at most ONE open bid (fixes review finding C3: double booking).
CREATE TABLE IF NOT EXISTS bid_holds (
    hold_id    TEXT PRIMARY KEY,
    worker_id  TEXT NOT NULL REFERENCES workers(worker_id),
    task_id    TEXT NOT NULL,
    zone_id    TEXT NOT NULL REFERENCES zones(zone_id),
    until_sim  DOUBLE PRECISION NOT NULL,
    released   INTEGER NOT NULL DEFAULT 0 CHECK (released IN (0,1))
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_one_open_hold_per_worker ON bid_holds(worker_id) WHERE released = 0;

CREATE TABLE IF NOT EXISTS worker_loans (
    loan_id    TEXT PRIMARY KEY,
    worker_id  TEXT NOT NULL REFERENCES workers(worker_id),
    from_zone  TEXT NOT NULL REFERENCES zones(zone_id),
    to_zone    TEXT NOT NULL REFERENCES zones(zone_id),
    task_id    TEXT,
    preemptive INTEGER NOT NULL DEFAULT 0 CHECK (preemptive IN (0,1)),
    starts_sim DOUBLE PRECISION NOT NULL,
    ends_sim   DOUBLE PRECISION,
    status     TEXT NOT NULL CHECK (status IN ('ACTIVE','ENDED'))
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_one_active_loan_per_worker ON worker_loans(worker_id) WHERE status = 'ACTIVE';

-- ------------------------------------------------------------------ tasks (10)
CREATE TABLE IF NOT EXISTS batches (
    batch_id     TEXT PRIMARY KEY,
    zone_id      TEXT NOT NULL REFERENCES zones(zone_id),
    task_ids     TEXT NOT NULL,
    sequence     TEXT NOT NULL,
    route_time_s DOUBLE PRECISION NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS tasks (
    task_id           TEXT PRIMARY KEY,
    order_id          TEXT REFERENCES orders(order_id),
    batch_id          TEXT,
    task_type         TEXT NOT NULL CHECK (task_type IN ('PICKING','PACKING','REPLENISHMENT','CONSOLIDATION',
                      'RETURN_TO_STOCK','TOTE_RECOVERY','CYCLE_COUNT')),
    state             TEXT NOT NULL CHECK (state IN ('CREATED','AVAILABLE','ADVERTISED','BIDDING','RESERVED',
                      'ACCEPTED','IN_PROGRESS','ON_HOLD','COMPLETED','CANCELLED','FAILED')),
    priority          TEXT NOT NULL CHECK (priority IN ('LOW','NORMAL','HIGH','URGENT')),
    owner_zone        TEXT NOT NULL REFERENCES zones(zone_id),
    location_id       TEXT NOT NULL REFERENCES locations(location_id),  -- pick location / return destination
    source_location   TEXT REFERENCES locations(location_id),           -- RETURN / TOTE_RECOVERY source
    graph_node        TEXT NOT NULL,
    sku               TEXT,
    quantity          INTEGER NOT NULL DEFAULT 1 CHECK (quantity >= 0),
    remaining_qty     INTEGER NOT NULL DEFAULT 1 CHECK (remaining_qty >= 0),
    picked_qty        INTEGER NOT NULL DEFAULT 0 CHECK (picked_qty >= 0),   -- in the tote right now
    required_caps     TEXT NOT NULL DEFAULT 'PICKING',
    est_duration_s    DOUBLE PRECISION NOT NULL DEFAULT 20,
    deadline_sim      DOUBLE PRECISION,
    depends_on        TEXT,
    queued_after      TEXT,                      -- look-ahead: RESERVED behind this live task, lease not started
    assigned_worker   TEXT REFERENCES workers(worker_id),
    reservation_id    TEXT,
    lease_expires_sim DOUBLE PRECISION,
    lease_paused_s    DOUBLE PRECISION,          -- remaining lease while ON_HOLD
    hold_return_state TEXT,                      -- state to return to after ON_HOLD
    reassign_count    INTEGER NOT NULL DEFAULT 0,
    hops              INTEGER NOT NULL DEFAULT 0,
    version           INTEGER NOT NULL DEFAULT 1,
    created_sim       DOUBLE PRECISION NOT NULL,
    updated_sim       DOUBLE PRECISION NOT NULL,
    CHECK (remaining_qty <= quantity)
);
CREATE INDEX IF NOT EXISTS ix_tasks_state ON tasks(state, owner_zone);
CREATE INDEX IF NOT EXISTS ix_tasks_order ON tasks(order_id);

CREATE TABLE IF NOT EXISTS task_history (
    task_id      TEXT NOT NULL REFERENCES tasks(task_id),
    from_state   TEXT,
    to_state     TEXT NOT NULL,
    actor        TEXT NOT NULL,
    reason       TEXT,
    causation_id TEXT,
    sim_time     DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_taskhist_task ON task_history(task_id, sim_time);

-- v2: bids carry raw cost components (JSON); the owner computes cost_s with the shared formula.
CREATE TABLE IF NOT EXISTS task_bids (
    bid_id      TEXT PRIMARY KEY,
    task_id     TEXT NOT NULL REFERENCES tasks(task_id),
    bidder_zone TEXT NOT NULL REFERENCES zones(zone_id),
    worker_id   TEXT NOT NULL REFERENCES workers(worker_id),
    components  TEXT NOT NULL,
    cost_s      DOUBLE PRECISION NOT NULL,
    won         INTEGER NOT NULL DEFAULT 0 CHECK (won IN (0,1)),
    sim_time    DOUBLE PRECISION NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_bids_task ON task_bids(task_id);

CREATE TABLE IF NOT EXISTS task_assignments (
    reservation_id TEXT PRIMARY KEY,
    task_id        TEXT NOT NULL REFERENCES tasks(task_id),
    worker_id      TEXT NOT NULL REFERENCES workers(worker_id),
    owner_zone     TEXT NOT NULL REFERENCES zones(zone_id),
    bid_id         TEXT,
    batch_id       TEXT,                                -- pick batch (07 F); members share one worker
    seq            INTEGER NOT NULL DEFAULT 0,          -- position in the batch's pick sequence
    queued         INTEGER NOT NULL DEFAULT 0 CHECK (queued IN (0,1)),   -- look-ahead reservation (07 A1)
    reserved_sim   DOUBLE PRECISION NOT NULL,
    accepted_sim   DOUBLE PRECISION,
    released_sim   DOUBLE PRECISION,
    release_reason TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS ux_one_active_reservation ON task_assignments(task_id) WHERE released_sim IS NULL;
-- One live task per worker. v2.1: a pick batch is one unit of work (members at seq 1..n share the head's worker),
-- and a worker may hold ONE queued look-ahead task behind its live one.
CREATE UNIQUE INDEX IF NOT EXISTS ux_one_active_task_per_worker ON task_assignments(worker_id)
    WHERE released_sim IS NULL AND queued = 0 AND seq = 0;
CREATE UNIQUE INDEX IF NOT EXISTS ux_one_batch_slot_per_worker ON task_assignments(worker_id, seq)
    WHERE released_sim IS NULL AND queued = 0;
CREATE UNIQUE INDEX IF NOT EXISTS ux_one_queued_task_per_worker ON task_assignments(worker_id)
    WHERE released_sim IS NULL AND queued = 1;

-- v2: every ledger command with an idempotency key is applied at most once. The key is bound to the
-- command, task and worker it was first used for; reusing it for anything else is refused.
CREATE TABLE IF NOT EXISTS ledger_commands (
    idempotency_key TEXT PRIMARY KEY,
    command         TEXT NOT NULL,
    result          TEXT,
    sim_time        DOUBLE PRECISION NOT NULL,
    task_id         TEXT,
    worker_id       TEXT
);

-- ------------------------------------------------------- agents / signals (05, 06, 25)
CREATE TABLE IF NOT EXISTS agent_status (
    agent_id           TEXT PRIMARY KEY,
    zone_id            TEXT REFERENCES zones(zone_id),
    mode               TEXT NOT NULL CHECK (mode IN ('NORMAL','AUTONOMOUS','DEGRADED','CUSTODY','OFFLINE')),
    last_heartbeat_sim DOUBLE PRECISION NOT NULL,
    health             DOUBLE PRECISION NOT NULL DEFAULT 1.0
);

CREATE TABLE IF NOT EXISTS agent_snapshots (
    agent_id TEXT NOT NULL,
    sim_time DOUBLE PRECISION NOT NULL,
    beliefs  TEXT NOT NULL,
    queues   TEXT NOT NULL,
    PRIMARY KEY (agent_id, sim_time)
);

CREATE TABLE IF NOT EXISTS signals (
    signal_id     TEXT PRIMARY KEY,
    signal_type   TEXT NOT NULL,
    zone_id       TEXT NOT NULL REFERENCES zones(zone_id),
    signal_key    TEXT NOT NULL,
    severity      TEXT NOT NULL CHECK (severity IN ('INFO','WARNING','CRITICAL')),
    field         DOUBLE PRECISION,
    sources       INTEGER NOT NULL DEFAULT 1,
    activated_sim DOUBLE PRECISION NOT NULL,
    ttl_s         DOUBLE PRECISION NOT NULL,
    cleared_sim   DOUBLE PRECISION,
    active        INTEGER NOT NULL DEFAULT 1 CHECK (active IN (0,1))
);
CREATE INDEX IF NOT EXISTS ix_signals_active ON signals(active, zone_id);

CREATE TABLE IF NOT EXISTS forecasts (
    zone_id          TEXT NOT NULL REFERENCES zones(zone_id),
    sim_time         DOUBLE PRECISION NOT NULL,
    load_now         DOUBLE PRECISION NOT NULL,
    load_60          DOUBLE PRECISION NOT NULL,
    load_300         DOUBLE PRECISION NOT NULL,
    arrivals_per_min DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (zone_id, sim_time)
);

CREATE TABLE IF NOT EXISTS decision_records (
    decision_id TEXT PRIMARY KEY,
    agent       TEXT NOT NULL,
    type        TEXT NOT NULL,
    subject     TEXT NOT NULL,
    level       TEXT NOT NULL,
    sim_time    DOUBLE PRECISION NOT NULL,
    payload     TEXT NOT NULL,          -- full DecisionRecord JSON
    actual_finish_sim DOUBLE PRECISION,  -- filled when the task finishes (prediction quality)
    outcome     TEXT                     -- JSON filled later: bids received (ADVERTISE), active time (SIGNAL) ...
);
CREATE INDEX IF NOT EXISTS ix_decisions_subject ON decision_records(subject);

CREATE TABLE IF NOT EXISTS estimators (
    est_key  TEXT PRIMARY KEY,          -- e.g. 'handle:W3:STD', 'edge:A-HUB:A-01'
    mean     DOUBLE PRECISION NOT NULL,
    m2       DOUBLE PRECISION NOT NULL DEFAULT 0,   -- Welford running variance
    n        INTEGER NOT NULL DEFAULT 0
);

-- -------------------------------------------------------- history / ops (12, 13, 14, 21)
CREATE TABLE IF NOT EXISTS messages (
    message_id     TEXT PRIMARY KEY,
    correlation_id TEXT,
    causation_id   TEXT,
    topic          TEXT NOT NULL,
    event          TEXT NOT NULL,
    sender         TEXT NOT NULL,
    sim_time       DOUBLE PRECISION NOT NULL,
    payload        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_messages_corr ON messages(correlation_id);

CREATE TABLE IF NOT EXISTS movements (
    worker_id TEXT NOT NULL,
    node      TEXT NOT NULL,
    sim_time  DOUBLE PRECISION NOT NULL
);

-- ------------------------------------------------------- movement slots (08, invariant 5)
-- A slot is a place with room for a limited number of movers (an aisle; a narrow aisle takes narrow_slot_movers).
-- A mover reserves the next slot before it starts towards it and holds it until it leaves; a reservation
-- covers [from_sim, expires_sim] and lapses unless renewed, so a mover that stops answering frees it.
CREATE TABLE IF NOT EXISTS movement_slots (
    node     TEXT PRIMARY KEY REFERENCES locations(location_id),
    capacity INTEGER NOT NULL CHECK (capacity >= 1),
    version  INTEGER NOT NULL DEFAULT 1        -- bumped by each reservation: serialises reservers of a slot
);

CREATE TABLE IF NOT EXISTS movement_reservations (
    reservation_id TEXT PRIMARY KEY,
    node           TEXT NOT NULL REFERENCES movement_slots(node),
    worker_id      TEXT NOT NULL REFERENCES workers(worker_id),
    from_sim       DOUBLE PRECISION NOT NULL,
    expires_sim    DOUBLE PRECISION NOT NULL,
    released_sim   DOUBLE PRECISION
);
CREATE INDEX IF NOT EXISTS ix_movement_reservations_live ON movement_reservations(node, released_sim);
CREATE INDEX IF NOT EXISTS ix_movement_reservations_worker ON movement_reservations(worker_id, released_sim);

-- Who is waiting for which full slot, for deadlock detection (a cycle of waits).
CREATE TABLE IF NOT EXISTS movement_waits (
    worker_id TEXT PRIMARY KEY REFERENCES workers(worker_id),
    node      TEXT NOT NULL REFERENCES movement_slots(node),
    since_sim DOUBLE PRECISION NOT NULL,
    seen_sim  DOUBLE PRECISION NOT NULL           -- last time the mover asked again; stale waits are ignored
);

CREATE TABLE IF NOT EXISTS incidents (
    incident_id  TEXT PRIMARY KEY,
    kind         TEXT NOT NULL,
    subject      TEXT NOT NULL,
    detected_sim DOUBLE PRECISION NOT NULL,
    impact       TEXT,
    action       TEXT,
    resolved_sim DOUBLE PRECISION
);

-- Active safety stops (spec 16). One row per target; the Safety Layer inserts on SAFETY_STOP and deletes
-- on SAFETY_CLEAR. Reservation commands refuse any task or worker a row covers.
CREATE TABLE IF NOT EXISTS safety_stops (
    stop_key  TEXT PRIMARY KEY,                -- <scope>-<target or 'all'>, same as the topic key
    scope     TEXT NOT NULL CHECK (scope IN ('ALL','ZONE','AISLE','RESOURCE')),
    target    TEXT,
    reason    TEXT NOT NULL,
    since_sim DOUBLE PRECISION NOT NULL
);

CREATE TABLE IF NOT EXISTS config (
    key        TEXT NOT NULL,
    scope      TEXT NOT NULL DEFAULT 'global',
    value      TEXT NOT NULL,
    profile    TEXT NOT NULL DEFAULT 'default',
    version    INTEGER NOT NULL DEFAULT 1,
    low_bound  DOUBLE PRECISION,
    high_bound DOUBLE PRECISION,
    PRIMARY KEY (key, scope, profile)
);

CREATE TABLE IF NOT EXISTS kpi_runs (
    run_id     TEXT NOT NULL,
    scenario   TEXT NOT NULL,
    mode       TEXT NOT NULL CHECK (mode IN ('A','B')),
    controller TEXT NOT NULL CHECK (controller IN ('BIOHIVE','B1_GREEDY','B2_OPTIMIZER','B3_NO_COOP')),
    seed       INTEGER NOT NULL,
    profile    TEXT NOT NULL DEFAULT 'default',
    git_commit TEXT,
    metric     TEXT NOT NULL,
    value      DOUBLE PRECISION NOT NULL,
    PRIMARY KEY (run_id, metric)
);

CREATE TABLE IF NOT EXISTS audit_logs (
    audit_id  TEXT PRIMARY KEY,
    actor     TEXT NOT NULL,
    action    TEXT NOT NULL,
    entity    TEXT NOT NULL,
    old_value TEXT,
    new_value TEXT,
    sim_time  DOUBLE PRECISION NOT NULL
);

-- ----------------------------------------------------------- views
DROP VIEW IF EXISTS v_available_stock;
CREATE VIEW v_available_stock AS
SELECT i.sku, i.location_id, l.zone_id, l.type, i.on_hand, i.reserved, i.on_hand - i.reserved AS available
FROM inventory i JOIN locations l ON l.location_id = i.location_id;

-- Available-to-promise per SKU: storage stock minus bound and soft reservations.
DROP VIEW IF EXISTS v_atp;
CREATE VIEW v_atp AS
SELECT p.sku,
       COALESCE((SELECT SUM(i.on_hand - i.reserved) FROM inventory i JOIN locations l ON l.location_id = i.location_id
                 WHERE i.sku = p.sku AND l.type IN ('RACK','SHELF')), 0)
     - COALESCE((SELECT SUM(s.qty_soft) FROM sku_reservations s WHERE s.sku = p.sku AND s.status = 'SOFT'), 0) AS atp
FROM products p;

DROP VIEW IF EXISTS v_zone_tasks;
CREATE VIEW v_zone_tasks AS
SELECT owner_zone AS zone_id,
       SUM(CASE WHEN state IN ('AVAILABLE','ADVERTISED','BIDDING') THEN 1 ELSE 0 END) AS waiting_tasks,
       SUM(CASE WHEN state IN ('RESERVED','ACCEPTED','IN_PROGRESS','ON_HOLD') THEN 1 ELSE 0 END) AS active_tasks
FROM tasks GROUP BY owner_zone;
