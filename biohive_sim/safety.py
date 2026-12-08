"""Safety Layer (component 16) and the stop view each Resource Agent keeps.

SafetyAgent ("safety-layer")
  * listens on biohive/safety/+. An operator (the dashboard) publishes SAFETY_STOP / SAFETY_CLEAR there,
    one retained message per target (topics.safety_key), so a clear replaces only its own stop
  * writes the stop into the database (Ledger.safety_stop / safety_clear). From then on no task or worker
    it covers can be reserved (rule 6: a hard constraint, never a score weight), and covered leased tasks
    go ON_HOLD with their lease paused
  * every tick Ledger.apply_safety() reconciles: tasks accepted after the stop are held too, and ON_HOLD
    tasks resume once no stop covers them, so a lost message or a restart cannot leave work stuck
  * an AISLE stop also closes the aisle to routing; the clear reopens it

SafetyView   the stops a Resource Agent has heard about; blocks() names the stop covering a place or worker.
"""
from __future__ import annotations

from typing import Optional

from biohive_contracts import Event, topics
from biohive_contracts.enums import SafetyScope
from biohive_contracts.models import SafetyCommand
from biohive_core.ledger import Ledger, LedgerError

from .runtime import Agent


class SafetyView:
    def __init__(self) -> None:
        self.stops: dict[str, dict] = {}

    def apply(self, event: Event, p: SafetyCommand) -> str:
        key = topics.safety_key(p.model_dump(mode="json"))
        if event == Event.SAFETY_STOP:
            self.stops[key] = {"stop_key": key, "scope": p.scope.value, "target": p.target, "src": "msg"}
        else:
            self.stops.pop(key, None)
        return key

    def blocks(self, *, zone: Optional[str] = None, node: Optional[str] = None,
               worker: Optional[str] = None) -> Optional[str]:
        for key, stop in sorted(self.stops.items()):
            if Ledger.stop_covers(stop, zone=zone, node=node, worker=worker):
                return key
        return None


class SafetyAgent(Agent):
    def __init__(self, ledger: Ledger, bus, clock, cfg, world, decision_sink=None):
        super().__init__("safety-layer", bus, clock, cfg, decision_sink)
        self.ledger, self.world = ledger, world
        self.closed: set[str] = set()                  # aisles this agent closed to routing
        self.pending: list[tuple[Event, SafetyCommand]] = []   # commands not yet in the ledger (ledger down)
        self.on(Event.SAFETY_STOP, self._on_command)
        self.on(Event.SAFETY_CLEAR, self._on_command)
        self.listen(topics.ALL_SAFETY)

    def _on_command(self, env, p: SafetyCommand) -> None:
        self.pending.append((env.event, p))
        if p.scope == SafetyScope.AISLE and p.target:
            if env.event == Event.SAFETY_STOP and p.target not in self.world.blocked:
                self.world.blocked.add(p.target)
                self.closed.add(p.target)
                self.world.invalidate()
            elif env.event == Event.SAFETY_CLEAR and p.target in self.closed:
                self.world.blocked.discard(p.target)
                self.closed.discard(p.target)
                self.world.invalidate()
        self._write()

    def _write(self) -> None:
        """Apply queued commands in order; keep the rest while the ledger is down."""
        now = self.clock.now()
        while self.pending and self.ledger.available:
            event, p = self.pending[0]
            try:
                if event == Event.SAFETY_STOP:
                    held = self.ledger.safety_stop(p.scope.value, p.target, p.reason, now)
                    self.stats["tasks_held"] += len(held)
                else:
                    self.stats["tasks_resumed"] += len(self.ledger.safety_clear(p.scope.value, p.target, now))
            except LedgerError:
                return
            self.pending.pop(0)

    def on_recover(self) -> None:
        """Re-subscribing redelivers the retained stop or clear of every target (a clear is retained for a
        day), so stops and clears sent while this agent was down are applied now."""
        if hasattr(self.bus, "unsubscribe_owner"):
            self.bus.unsubscribe_owner(self.name)
            self.listen(topics.ALL_SAFETY)

    def step(self, dt: float) -> None:
        self._write()
        if self.pending:
            return
        try:
            held, resumed = self.ledger.apply_safety(self.clock.now())
        except LedgerError:
            return
        self.stats["tasks_held"] += len(held)
        self.stats["tasks_resumed"] += len(resumed)
