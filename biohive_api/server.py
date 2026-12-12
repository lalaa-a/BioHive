"""BioHive API gateway and live feed for the dashboard (spec components 15 and 18, mode A).

One process runs one Simulation, stepped in real time at an adjustable speed, inside the server's
event loop. Every endpoint is `async def`, so the simulation and the database are only ever touched
from that one thread: no locks, and SQLite stays safe.

    uvicorn biohive_api.server:app --port 8000        # then open the dashboard (dashboard/README.md)

Without tokens it serves this machine only; set BIOHIVE_TOKEN to host it (biohive_api/auth.py,
docs/hosting.md).

Reads come from the database (the authority), never from remembered messages: task messages expire
after 30 s, so a dashboard opened late would otherwise miss state. Actions go in the way an operator's
would: orders through core services, faults as SIM_COMMAND, safety stops as SAFETY_STOP on the bus.
`/api/stream` forwards every bus message (except high-rate telemetry) to the browser as it is sent.
"""
from __future__ import annotations

import asyncio
import json
import logging
import math
import random
import time
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal, Optional

from fastapi import FastAPI, HTTPException, Query, Request, Response, WebSocket, WebSocketDisconnect
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from biohive_api.auth import COOKIE, SESSION_S, Auth, is_local_host, is_loopback, session_expiry
from biohive_contracts import Controller, Event, Priority, topics
from biohive_contracts.enums import SafetyScope
from biohive_sim.sim import Simulation

# High-rate telemetry the snapshot already covers; not forwarded to keep the feed readable.
QUIET = {Event.WORKER_LOCATION, Event.AGENT_HEARTBEAT, Event.RESOURCE_HEARTBEAT, Event.MOVEMENT_INTENT}
# SIM_COMMAND values Simulation.command() implements (the contract lists more for later).
COMMANDS = {"MAKE_UNAVAILABLE", "RESTORE", "DISCONNECT_COORDINATOR", "DISCONNECT_ZONE", "RECONNECT",
            "FORCE_CONGESTION", "CLEAR_CONGESTION", "BLOCK_AISLE", "UNBLOCK_AISLE", "PARTITION", "HEAL",
            "SET_MESSAGE_LOSS", "SET_DELAY", "DATABASE_DOWN", "DATABASE_UP", "SHORT_STOCK"}
SPEEDS = (0.5, 1, 2, 5, 10, 20)
FEED_LIMIT = 400                     # messages sent to a client that connects late
CLIENT_QUEUE = 256                   # batches a slow browser may fall behind before it is dropped
MAX_STREAMS = 64                     # live feeds open at once; more are refused until one closes
AUTH = Auth.from_env()               # refuses to start on a malformed token
log = logging.getLogger("biohive_api")


def _clean(v):
    """JSON cannot carry NaN or infinity: send null instead."""
    if isinstance(v, float) and not math.isfinite(v):
        return None
    if isinstance(v, dict):
        return {k: _clean(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_clean(x) for x in v]
    return v


class Runner:
    """Owns the Simulation and its real-time loop."""

    def __init__(self, seed: int = 1, controller: str = "BIOHIVE") -> None:
        # One bounded queue per browser, drained by that connection's own task: a slow client never
        # blocks the simulation loop, and every client gets messages in publish order.
        self.clients: dict[WebSocket, asyncio.Queue] = {}
        self.speed, self.paused = 1.0, False
        self.arrivals_per_min = 0.0
        self.reset(seed, controller)

    def reset(self, seed: int, controller: str) -> None:
        self.sim = Simulation(seed=seed, controller=controller)
        self.seed, self.controller = seed, Controller(controller)
        self.error: Optional[str] = None      # set when a simulation step raised; the run is paused
        self.rng = random.Random(seed)
        self.cursor, self.order_n, self._debt = 0, 0, 0.0
        self.recent: list[dict] = []          # last FEED_LIMIT forwarded messages, for new clients
        self.skus = [r["sku"] for r in self.sim.db.all(
            "SELECT sku FROM inventory GROUP BY sku HAVING SUM(on_hand - reserved) > 0 ORDER BY sku")]

    # ------------------------------------------------------------ time
    def advance(self, wall_s: float) -> None:
        if self.paused:
            return
        self._debt += wall_s * self.speed
        steps = min(int(self._debt), 50)          # never fall far behind on a slow machine
        self._debt -= int(self._debt)
        for _ in range(steps):
            self._arrivals()
            self.sim.step()

    def step_once(self) -> None:
        self._arrivals()
        self.sim.step()

    def _arrivals(self) -> None:
        if self.arrivals_per_min > 0 and self.rng.random() < self.arrivals_per_min / 60.0:
            self.random_order()

    # ------------------------------------------------------------ orders
    def next_order_id(self) -> str:
        self.order_n += 1
        return f"WEB-{self.order_n:04d}"

    def random_order(self) -> tuple[str, bool, str]:
        n = self.rng.choice((1, 1, 2, 2, 3))
        lines = [(sku, self.rng.randint(1, 3)) for sku in self.rng.sample(self.skus, min(n, len(self.skus)))]
        prio = self.rng.choices(["LOW", "NORMAL", "HIGH", "URGENT"], weights=[2, 6, 2, 0.5])[0]
        oid = self.next_order_id()
        ok, why = self.sim.submit_order(oid, lines, prio)
        return oid, ok, why

    # ------------------------------------------------------------ feed
    def drain_feed(self) -> list[dict]:
        log = self.sim.bus.log
        out = []
        for e in log[self.cursor:]:
            env = e.env
            if env.event in QUIET:
                continue
            out.append({"t": e.t, "topic": e.topic, "event": env.event.value, "sender": env.sender,
                        "message_id": env.message_id, "correlation_id": env.correlation_id,
                        "dropped": bool(e.dropped), "payload": env.payload})
        self.cursor = len(log)
        if out:
            self.recent = (self.recent + out)[-FEED_LIMIT:]
        return _clean(out)

    def broadcast(self, items: list[dict]) -> None:
        if items:
            self.publish({"type": "messages", "items": items})

    def publish(self, msg: dict) -> None:
        """Queue a message for every connected browser; one that has fallen too far behind is dropped."""
        if not self.clients:
            return
        text = json.dumps(msg, default=str)
        for ws, q in list(self.clients.items()):
            try:
                q.put_nowait(text)
            except asyncio.QueueFull:
                del self.clients[ws]
                while not q.empty():
                    q.get_nowait()
                q.put_nowait(None)                 # tells its sender to close the connection

    # ------------------------------------------------------------ read model
    def snapshot(self) -> dict:
        sim, db, world = self.sim, self.sim.db, self.sim.world
        workers = []
        for r in sorted(sim.resources.values(), key=lambda r: r.id):
            nxt = r.path[0] if r.path and r.edge_progress > 0 else None
            x, y = world.position(r.node, nxt, r.edge_progress)
            workers.append({
                "id": r.id, "type": r.rtype.value, "home_zone": str(r.home_zone), "zone": str(r.zone),
                "node": r.node, "x": round(x, 2), "y": round(y, 2), "status": r.status.value, "phase": r.phase,
                "task_id": r.task.task_id if r.task else None, "battery": r.battery, "alive": r.alive,
                "halted": r.halt_reason() if r.alive else None, "distance_m": round(r.dist_m, 1)})
        waiting = {z["owner_zone"]: z["n"] for z in db.all(
            "SELECT owner_zone, COUNT(*) AS n FROM tasks WHERE state IN ('AVAILABLE','ADVERTISED','BIDDING') "
            "GROUP BY owner_zone")}
        zones = []
        for zid, z in sorted(sim.zones.items()):
            zones.append({
                "zone": zid, "alive": z.alive, "mode": z.mode.value, "load_now": round(z.load_now, 3),
                "load_60": round(z.load_60, 3), "waiting": waiting.get(zid, 0),
                "open_ads": len(z.cnet.open_ads), "loans_out": len(z.loans_out),
                "custody": sorted(z.custody), "signals": len(z.signals.active_signal_ids()),
                "congested": sorted(z.signals.active_aisles),
                "field": {a: round(v, 3) for a, v in z.signals.phi.items()}})
        aisles = {a: {"occupancy": round(world.occupancy(a), 3), "blocked": a in world.blocked,
                      "forced": a in world.forced} for a in world.capacity}
        tasks = db.all("SELECT task_id, order_id, task_type, state, priority, owner_zone, graph_node, sku, quantity, "
                       "remaining_qty, assigned_worker, lease_expires_sim, reassign_count, hops, batch_id, updated_sim "
                       "FROM tasks WHERE state NOT IN ('COMPLETED','CANCELLED','FAILED') "
                       "UNION ALL SELECT * FROM (SELECT task_id, order_id, task_type, state, priority, owner_zone, "
                       "graph_node, sku, quantity, remaining_qty, assigned_worker, lease_expires_sim, reassign_count, "
                       "hops, batch_id, updated_sim FROM tasks WHERE state IN ('COMPLETED','CANCELLED','FAILED') "
                       "ORDER BY updated_sim DESC LIMIT 60) ORDER BY task_id")
        orders = db.all("SELECT order_id, priority, status, arrival_sim, due_sim, ready_sim, reason FROM orders "
                        "ORDER BY arrival_sim DESC, order_id DESC LIMIT 150")
        counts = {r["status"]: r["n"] for r in db.all("SELECT status, COUNT(*) AS n FROM orders GROUP BY status")}
        coord = sim.coordinator
        return _clean({
            "system": {"sim_time": sim.clock.now(), "speed": self.speed, "paused": self.paused, "seed": self.seed,
                       "controller": self.controller.value, "ledger_available": sim.ledger.available,
                       "coordinator_alive": coord.alive, "coordinator_mode": coord.mode.value,
                       "bus_loss": sim.bus.loss, "bus_delay_s": sim.bus.delay_s,
                       "arrivals_per_min": self.arrivals_per_min,
                       "invariant_violations": len(sim.monitor.violations), "contract_errors": len(sim.bus.errors),
                       "error": self.error,
                       "partitions": sorted("-".join(sorted(p)) for p in sim.bus.partition)},
            "workers": workers, "zones": zones, "aisles": aisles, "tasks": tasks, "orders": orders,
            "order_counts": counts, "stops": db.all("SELECT * FROM safety_stops ORDER BY stop_key")})

    def layout(self) -> dict:
        db = self.sim.db
        return {"locations": db.all("SELECT location_id, zone_id, type, parent_id, graph_node, x, y, capacity "
                                    "FROM locations WHERE type IN ('ZONE_HUB','AISLE','PACKING','CHARGING')"),
                "edges": db.all("SELECT from_node, to_node, distance_m, narrow FROM location_edges"),
                "zones": db.all("SELECT zone_id, name, neighbor_zones FROM zones ORDER BY zone_id"),
                "products": db.all("SELECT p.sku, p.name, COALESCE(SUM(i.on_hand - i.reserved), 0) AS available "
                                   "FROM products p LEFT JOIN inventory i ON i.sku = p.sku "
                                   "AND i.location_id NOT LIKE 'TOTE-%' AND i.location_id <> 'STAGING-01' "
                                   "GROUP BY p.sku, p.name ORDER BY p.sku"),
                # rack slots and what they hold, for SHORT_STOCK
                "slots": db.all("SELECT i.location_id, i.sku, l.parent_id AS aisle FROM inventory i "
                                "JOIN locations l ON l.location_id = i.location_id WHERE l.type = 'RACK' "
                                "ORDER BY i.location_id")}


# ================================================================ HTTP and WebSocket
runner = Runner()


@asynccontextmanager
async def lifespan(app: FastAPI):
    async def loop():
        last = time.monotonic()
        while True:
            await asyncio.sleep(0.1)
            now = time.monotonic()
            try:
                runner.advance(now - last)
            except Exception as exc:               # keep serving; pause and show the error instead
                log.exception("simulation step failed")
                runner.paused, runner.error = True, f"{type(exc).__name__}: {exc}"
            last = now
            runner.broadcast(runner.drain_feed())
    task = asyncio.create_task(loop())
    yield
    task.cancel()


_hidden = {"docs_url": None, "redoc_url": None, "openapi_url": None} if AUTH.enabled else {}
app = FastAPI(title="BioHive API", lifespan=lifespan, **_hidden)

OPEN_PATHS = {"/api/health", "/api/session", "/api/login", "/api/logout"}   # reachable before signing in
LOCAL_ONLY = "local mode serves only this machine; set BIOHIVE_TOKEN to host it (docs/hosting.md)"


def _same_origin(origin: Optional[str], host: Optional[str]) -> bool:
    """A browser request from another site carries its Origin; only this server's own pages may act."""
    return origin is None or (host is not None and origin.split("://", 1)[-1] == host)


def _refusal(request: Request) -> Optional[JSONResponse]:
    if request.method not in ("GET", "HEAD") and not _same_origin(request.headers.get("origin"), request.headers.get("host")):
        return JSONResponse({"detail": "cross-origin request refused"}, status_code=403)
    client = request.client.host if request.client else "?"
    if not AUTH.enabled and not (is_loopback(client) and is_local_host(request.headers.get("host"))):
        return JSONResponse({"detail": LOCAL_ONLY}, status_code=403)
    path = request.url.path
    if path.startswith("/api/") and path not in OPEN_PATHS:
        role = AUTH.role(request.headers, request.cookies, client)
        if role is None:
            return JSONResponse({"detail": "sign in first"}, status_code=401)
        if request.method not in ("GET", "HEAD") and role != "operator":
            return JSONResponse({"detail": "viewers can watch but not act"}, status_code=403)
    return None


@app.middleware("http")
async def guard(request: Request, call_next):
    response = _refusal(request) or await call_next(request)
    host = request.headers.get("host", "")
    h = response.headers
    h["Content-Security-Policy"] = (
        "default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data: blob:; "
        f"font-src 'self' data:; connect-src 'self' ws://{host} wss://{host}; worker-src 'self' blob:; "
        "object-src 'none'; base-uri 'none'; frame-ancestors 'none'; form-action 'self'")
    h["X-Content-Type-Options"] = "nosniff"
    h["X-Frame-Options"] = "DENY"
    h["Referrer-Policy"] = "no-referrer"
    h["Cross-Origin-Opener-Policy"] = "same-origin"
    if request.url.scheme == "https":
        h["Strict-Transport-Security"] = "max-age=31536000"
    if request.url.path.startswith("/api/"):
        h["Cache-Control"] = "no-store"
    return response


@app.exception_handler(RequestValidationError)
async def invalid_request(request: Request, exc: RequestValidationError) -> JSONResponse:
    """422 without echoing the input back: it may hold a token, or text that cannot be encoded."""
    detail = "; ".join(f"{'.'.join(str(x) for x in e.get('loc', ())[1:]) or 'body'}: {e.get('msg', 'invalid')}"
                       for e in exc.errors())
    return JSONResponse({"detail": detail}, status_code=422)


class LoginIn(BaseModel):
    token: str = Field(min_length=1, max_length=512)


@app.get("/api/health")
async def health() -> JSONResponse:
    ok = runner.error is None                      # 503 makes the container's healthcheck fail
    return JSONResponse({"ok": ok}, status_code=200 if ok else 503)


@app.get("/api/session")
async def session(request: Request) -> dict:
    client = request.client.host if request.client else "?"
    return {"auth": AUTH.enabled, "role": AUTH.role(request.headers, request.cookies, client)}


@app.post("/api/login")
async def login(body: LoginIn, request: Request, response: Response) -> dict:
    if not AUTH.enabled:
        return {"role": "operator"}
    client = request.client.host if request.client else "?"
    if AUTH.locked_out(client):
        raise HTTPException(429, "too many wrong tokens; wait a few minutes")
    role = AUTH.role_for_token(body.token)
    if role is None:
        AUTH.failed(client)
        raise HTTPException(401, "wrong token")
    response.set_cookie(COOKIE, AUTH.issue(role), max_age=SESSION_S, path="/", httponly=True,
                        samesite="strict", secure=request.url.scheme == "https")
    return {"role": role}


@app.post("/api/logout")
async def logout(response: Response) -> dict:
    response.delete_cookie(COOKIE, path="/")
    return {"ok": True}


class ControlIn(BaseModel):
    action: Literal["pause", "resume", "step", "speed", "reset", "arrivals"]
    speed: Optional[float] = None
    seed: Optional[int] = None
    controller: Optional[Literal["BIOHIVE", "B1_GREEDY", "B2_OPTIMIZER", "B3_NO_COOP"]] = None
    per_min: Optional[float] = Field(default=None, ge=0, le=60)


class OrderLine(BaseModel):
    sku: str
    quantity: int = Field(ge=1, le=50)


class OrderIn(BaseModel):
    lines: list[OrderLine] = Field(min_length=1, max_length=10)
    priority: Priority = Priority.NORMAL
    prefer_zones: Optional[list[Literal["A", "B", "C", "D"]]] = None


class CommandIn(BaseModel):
    command: str
    params: dict[str, str | int | float | bool] = {}


class SafetyIn(BaseModel):
    scope: SafetyScope = SafetyScope.ALL
    target: Optional[str] = None
    reason: str = Field(default="OPERATOR", min_length=1, max_length=60)


@app.get("/api/state")
async def state() -> dict:
    return runner.snapshot()


@app.get("/api/layout")
async def layout() -> dict:
    return runner.layout()


@app.get("/api/kpis")
async def kpis() -> dict:
    return _clean(runner.sim.kpis())


@app.get("/api/tasks/{task_id}")
async def task_detail(task_id: str) -> dict:
    db = runner.sim.db
    t = db.one("SELECT * FROM tasks WHERE task_id = ?", (task_id,))
    if t is None:
        raise HTTPException(404, f"unknown task {task_id}")
    history = db.all("SELECT from_state, to_state, actor, reason, sim_time FROM task_history WHERE task_id = ? "
                     "ORDER BY sim_time, rowid", (task_id,))
    return _clean({"task": t, "history": history, "decisions": _decisions("subject = ?", (task_id,), 20)})


@app.get("/api/stock")
async def stock(sku: Optional[str] = Query(None, max_length=40), zone: Optional[str] = Query(None, max_length=8),
                racks_only: bool = False, include_empty: bool = False) -> list[dict]:
    """Stock as the database records it, per location and SKU: rack slots, workers' totes and staging.
    `available` is on hand minus the units bound to a task at that location; soft reservations made when
    an order is accepted are per SKU and not subtracted here (see v_atp for what can still be promised).
    Empty rows (a tote after its pick moved on) are left out unless include_empty is set. A shortage
    injected with SHORT_STOCK shows only once a picker finds it: the record is what the Ledger believes."""
    where, args = ["1 = 1" if include_empty else "i.on_hand > 0"], []
    if sku:
        where.append("i.sku = ?")
        args.append(sku)
    if zone:
        where.append("l.zone_id = ?")
        args.append(zone)
    if racks_only:
        where.append("l.type = 'RACK'")
    return _clean(runner.sim.db.all(
        "SELECT i.location_id, l.type, l.zone_id AS zone, CASE WHEN l.type = 'RACK' THEN l.parent_id END AS aisle, "
        "i.sku, i.on_hand, i.reserved, i.on_hand - i.reserved AS available, i.updated_sim "
        "FROM inventory i JOIN locations l ON l.location_id = i.location_id "
        f"WHERE {' AND '.join(where)} ORDER BY l.zone_id, i.location_id, i.sku", tuple(args)))


@app.get("/api/decisions")
async def decisions(limit: int = 100, agent: Optional[str] = None) -> list[dict]:
    where, args = ("agent = ?", (agent,)) if agent else ("1 = 1", ())
    return _decisions(where, args, max(1, min(limit, 500)))


def _decisions(where: str, args: tuple, limit: int) -> list[dict]:
    rows = runner.sim.db.all(f"SELECT payload, outcome FROM decision_records WHERE {where} "
                             f"ORDER BY sim_time DESC, decision_id DESC LIMIT {int(limit)}", args)
    out = []
    for r in rows:
        rec = json.loads(r["payload"])
        rec["outcome"] = json.loads(r["outcome"]) if r["outcome"] else None
        out.append(rec)
    return _clean(out)


@app.post("/api/control")
async def control(c: ControlIn) -> dict:
    if c.action == "pause":
        runner.paused = True
    elif c.action == "resume":
        runner.paused = False
    elif c.action == "step":
        try:
            runner.step_once()
        except Exception as exc:
            log.exception("simulation step failed")
            runner.error = f"{type(exc).__name__}: {exc}"
        runner.broadcast(runner.drain_feed())
    elif c.action == "speed":
        if c.speed not in SPEEDS:
            raise HTTPException(422, f"speed must be one of {SPEEDS}")
        runner.speed = float(c.speed)
    elif c.action == "arrivals":
        runner.arrivals_per_min = float(c.per_min or 0)
    elif c.action == "reset":
        runner.reset(c.seed if c.seed is not None else runner.seed, c.controller or runner.controller.value)
        runner.publish({"type": "reset"})
    return runner.snapshot()["system"]


@app.post("/api/orders")
async def submit_order(o: OrderIn) -> dict:
    oid = runner.next_order_id()
    ok, why = runner.sim.submit_order(oid, [(l.sku, l.quantity) for l in o.lines], o.priority, prefer_zones=o.prefer_zones)
    return {"order_id": oid, "accepted": ok, "reason": why}


@app.post("/api/orders/random")
async def random_orders(n: int = Query(1, ge=1, le=50)) -> list[dict]:
    return [{"order_id": oid, "accepted": ok, "reason": why}
            for oid, ok, why in (runner.random_order() for _ in range(max(1, min(n, 50))))]


@app.post("/api/orders/{order_id}/cancel")
async def cancel_order(order_id: str) -> dict:
    try:
        returns = runner.sim.cancel_order(order_id)
    except Exception as exc:                       # Ledger Rejected: not cancellable
        raise HTTPException(409, str(exc)) from exc
    return {"order_id": order_id, "return_tasks": returns}


@app.post("/api/commands")
async def command(c: CommandIn) -> dict:
    if c.command not in COMMANDS:
        raise HTTPException(422, f"unknown command {c.command}; use one of {sorted(COMMANDS)}")
    runner.sim.command(c.command, **_check_params(c.command, c.params))
    runner.broadcast(runner.drain_feed())
    return {"ok": True}


def _check_params(command: str, params: dict) -> dict:
    """Validate before the command is published, so the bus never shows a command that did not happen."""
    sim = runner.sim
    zones, aisles, workers = set(sim.zones), set(sim.world.capacity), set(sim.resources)
    locations = {r["location_id"] for r in sim.db.all("SELECT location_id FROM locations")}

    def one_of(name, known):
        return lambda v: v if isinstance(v, str) and v in known else _bad(f"{name} must be one of {sorted(known)}")

    def number(lo, hi, integer=False):
        def check(v):
            if isinstance(v, bool) or not isinstance(v, (int, float)) or not math.isfinite(v) or not lo <= v <= hi \
                    or (integer and int(v) != v):
                _bad(f"must be {'an integer' if integer else 'a number'} in [{lo}, {hi}]")
            return int(v) if integer else float(v)
        return check

    spec = {
        "MAKE_UNAVAILABLE": {"worker_id": one_of("worker_id", workers)},
        "RESTORE": {"worker_id": one_of("worker_id", workers)},
        "DISCONNECT_COORDINATOR": {},
        "DISCONNECT_ZONE": {"zone": one_of("zone", zones)},
        "RECONNECT": {"zone?": one_of("zone", zones)},
        "FORCE_CONGESTION": {"aisle": one_of("aisle", aisles), "occupancy?": number(0, 1)},
        "CLEAR_CONGESTION": {"aisle": one_of("aisle", aisles)},
        "BLOCK_AISLE": {"aisle": one_of("aisle", aisles)},
        "UNBLOCK_AISLE": {"aisle": one_of("aisle", aisles)},
        "PARTITION": {"a": one_of("a", zones), "b": one_of("b", zones)},
        "HEAL": {"a": one_of("a", zones), "b": one_of("b", zones)},
        "SET_MESSAGE_LOSS": {"loss": number(0, 1)},
        "SET_DELAY": {"delay_s": number(0, 60)},
        "DATABASE_DOWN": {},
        "DATABASE_UP": {},
        "SHORT_STOCK": {"sku": one_of("sku", {s for s in runner.skus} | {r["sku"] for r in sim.db.all("SELECT sku FROM products")}),
                        "location": one_of("location", locations), "missing": number(1, 1000, integer=True)},
    }[command]
    out = {}
    for key, check in spec.items():
        name = key.rstrip("?")
        if name in params:
            out[name] = check(params[name])
        elif not key.endswith("?"):
            _bad(f"{command} needs {name}")
    extra = set(params) - {k.rstrip("?") for k in spec}
    if extra:
        _bad(f"{command} does not take {sorted(extra)}")
    if command in ("PARTITION", "HEAL") and out["a"] == out["b"]:
        _bad(f"{command} needs two different zones")
    return out


def _bad(why: str):
    raise HTTPException(422, why)


@app.post("/api/safety/{action}")
async def safety(action: Literal["stop", "clear"], s: SafetyIn) -> dict:
    sim = runner.sim
    target = None if s.scope == SafetyScope.ALL else (s.target or None)
    known = {SafetyScope.ZONE: set(sim.zones), SafetyScope.AISLE: set(sim.world.capacity),
             SafetyScope.RESOURCE: set(sim.resources)}.get(s.scope)
    if known is not None and target not in known:
        raise HTTPException(422, f"a {s.scope.value} {action} needs a target, one of {sorted(known)}")
    event = Event.SAFETY_STOP if action == "stop" else Event.SAFETY_CLEAR
    (sim.safety_stop if action == "stop" else sim.safety_clear)(s.scope.value, target, s.reason)
    sent = next(e for e in reversed(sim.bus.log) if e.env.event == event and e.env.sender == sim.console.name)
    runner.broadcast(runner.drain_feed())
    if sent.dropped:                               # the bus lost it: say so rather than report a stop that is not there
        raise HTTPException(503, f"{event.value} was lost on the bus (message loss {sim.bus.loss:.0%}); send it again")
    key = topics.safety_key({"scope": s.scope.value, "target": target})
    # "sent": delivered on the next tick and written to the ledger then. "pending": the ledger is down, so the
    # Safety Layer queues it until the ledger returns (stopped areas are only enforced from the ledger).
    return {"ok": True, "stop_key": key, "status": "sent" if sim.ledger.available else "pending"}


@app.websocket("/api/stream")
async def stream(ws: WebSocket) -> None:
    client = ws.client.host if ws.client else "?"
    local_ok = is_loopback(client) and is_local_host(ws.headers.get("host"))
    if not _same_origin(ws.headers.get("origin"), ws.headers.get("host")) \
            or (not AUTH.enabled and not local_ok) or AUTH.role(ws.headers, ws.cookies, client) is None:
        await ws.close(code=1008)
        return
    # A feed opened with a session ends when the session does (bearer tokens do not expire).
    expires = session_expiry(ws.cookies.get(COOKIE)) if AUTH.enabled and "authorization" not in ws.headers else None
    if len(runner.clients) >= MAX_STREAMS:
        await ws.close(code=1013)
        return
    await ws.accept()
    q: asyncio.Queue = asyncio.Queue(maxsize=CLIENT_QUEUE)
    # The backlog goes first in the same queue, so nothing published meanwhile is lost or reordered;
    # "backlog" replaces whatever the browser had (a reconnect must not duplicate messages).
    q.put_nowait(json.dumps({"type": "backlog", "items": runner.recent}, default=str))
    runner.clients[ws] = q

    async def sender():
        while True:
            left = None if expires is None else expires - time.time()
            if left is not None and left <= 0:
                await ws.close(code=1008)          # the session ended; the browser signs in again
                return
            try:
                text = await asyncio.wait_for(q.get(), timeout=left)
            except TimeoutError:
                continue
            if text is None:
                break
            await ws.send_text(text)
        await ws.close(code=1013)                  # fell too far behind; the browser reconnects

    task = asyncio.create_task(sender())
    try:
        while (await ws.receive())["type"] != "websocket.disconnect":
            pass                                   # clients send nothing; this waits for the close
    except (WebSocketDisconnect, RuntimeError):
        pass
    finally:
        runner.clients.pop(ws, None)
        task.cancel()


# The built dashboard, when present (npm run build in dashboard/), is served from the same origin.
_DIST = Path(__file__).resolve().parent.parent / "dashboard" / "dist"
if _DIST.is_dir():
    app.mount("/", StaticFiles(directory=_DIST, html=True), name="dashboard")
