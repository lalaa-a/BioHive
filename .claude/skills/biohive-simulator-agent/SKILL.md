---
name: biohive-simulator-agent
description: Add or change an agent, a Ledger command or a demo scenario in the BioHive simulator. Use when building or changing a component such as allocation, signals, movement, safety or recovery.
---

# Agents, Ledger commands and scenarios

Read `biohive_sim/runtime.py` (the base every agent uses) and the docstring at the top of the module
you change. `biohive_sim/safety.py` (on `feat/safety-stop` until merged) is a short complete example.

## Shape of an agent

```python
from biohive_contracts import Event, topics

from .runtime import Agent


class MyAgent(Agent):
    def __init__(self, ledger, bus, clock, cfg, decision_sink=None):
        super().__init__("my-agent", bus, clock, cfg, decision_sink)   # unique name: own messages are ignored
        self.ledger = ledger
        self.on(Event.TASK_COMPLETED, self._on_done)   # register a handler, then
        self.listen(topics.ALL_ZONE_TASKS)             # subscribe to the topic that carries it

    def _on_done(self, env, payload):                  # payload is already typed; handled at the next tick
        ...

    def step(self, dt):                                # once per simulated tick, after the inbox is drained
        ...
```

Publish with `self.send(event, payload, correlation_id=..., zone=...)`. Record each real decision
with `self.decision(...)`. Register the agent in `Simulation.__init__` (`sim.py`) by adding it to
`self.agents`; tick order follows that list.

## Rules

- Take time from `self.clock.now()`. Seed any randomness from the run's seed.
- Read shared state from the Ledger, not from remembered messages; messages are hints.
- Change shared state only with a Ledger command and catch `Conflict` and `Rejected`.
- A new Ledger command runs in `with self.db.tx():`, checks its source state with `_require`, moves
  tasks with `_set_state` (CAS plus `task_history`), accepts an idempotency key if a resource sends
  it, and publishes through `_pending` and `_flush()`.
- Read parameters with `self.cfg["key"]`; add new keys through the contract-change skill.
- Handlers must tolerate duplicates, loss and reordering. Test with the `message-loss` scenario.

## New scenario

Write a function in `biohive_sim/scenarios.py` that builds a `Simulation`, drives it and returns it,
and add it to `SCENARIOS`. `run_demo.py --list` and the scenario tests pick it up.

## Verify

Run `python -m pytest -q` and the scenarios you touched; each must report no invariant violations
and no contract errors. Add a test in `tests/`. If the change could move evaluation numbers, compare
`sim.kpis()` before and after on a few scenarios and say so in the pull request.
