"""Contract tests: events, models, envelope v2, topics v2, state machine v2, config, cost function."""
import json
from pathlib import Path

import pytest

from biohive_contracts import Config, PARAMS, cost_seconds, field_update, response_probability, topics, zones_within
from biohive_contracts.enums import Event, TaskState, ZoneId
from biohive_contracts.envelope import DuplicateFilter, Envelope, make_envelope, route
from biohive_contracts.models import (
    PAYLOAD_MODELS, AgentHeartbeat, CostComponents, TaskBid, TaskStatus,
)
from biohive_contracts.state_machine import (
    FINAL_STATES, LEASED_STATES, IllegalTransition, assert_transition, can_transition,
)

HERE = Path(__file__).parent.parent


# ---------------------------------------------------------------- events and models
def test_every_event_has_a_payload_model():
    assert set(Event) == set(PAYLOAD_MODELS)


def test_every_fixture_validates_and_routes_to_its_topic():
    for e in Event:
        doc = json.loads((HERE / "fixtures" / f"{e.value}.json").read_text())
        env = Envelope.model_validate(doc["envelope"])
        assert env.event == e and env.parsed() is not None
        zone = doc["topic"].split("/")[2] if e in topics.ADDRESSED else None
        assert route(env, zone)[0] == doc["topic"]


def test_unknown_field_is_rejected():
    c = CostComponents(t_travel=1, t_queue=0, t_cong=0, t_handle=1, load=0)
    with pytest.raises(Exception):
        TaskBid(bid_id="B", task_id="T", bidder_zone="A", worker_id="W1", components=c, bidder_cost_s=2,
                hold_until_sim=3, typo_field=1)


def test_envelope_rejects_wrong_payload_and_wrong_model():
    with pytest.raises(Exception):
        Envelope(event=Event.TASK_BID, sender="x", sim_time=0, expires_at_sim=5, payload={"task_id": "T1"})
    with pytest.raises(TypeError):
        make_envelope(Event.TASK_BID, "x", TaskStatus(task_id="T1", state=TaskState.CREATED), sim_time=0)


def test_expiry_is_on_the_sim_clock_and_dedup_works():
    env = make_envelope(Event.AGENT_HEARTBEAT, "a", AgentHeartbeat(agent_id="a", sim_time=10), sim_time=10)
    assert env.schema_version == 2
    assert env.expires_at_sim == 10 + topics.ttl_for(Event.AGENT_HEARTBEAT)
    assert not env.is_expired(20) and env.is_expired(25)
    f = DuplicateFilter()
    assert not f.seen(env) and f.seen(env)


def test_causation_id_round_trips():
    env = make_envelope(Event.AGENT_HEARTBEAT, "a", AgentHeartbeat(agent_id="a", sim_time=0), sim_time=0,
                        correlation_id="ORD-1", causation_id="MSG-parent")
    back = Envelope.model_validate_json(env.model_dump_json())
    assert back.causation_id == "MSG-parent" and back.correlation_id == "ORD-1"


# ---------------------------------------------------------------- topics v2
def test_advertisements_and_bids_are_addressed_per_zone():
    adv = json.loads((HERE / "fixtures" / "TASK_ADVERTISEMENT.json").read_text())["envelope"]
    with pytest.raises(ValueError):
        topics.topic_for(Event.TASK_ADVERTISEMENT, adv["payload"])          # address is required
    assert topics.topic_for(Event.TASK_ADVERTISEMENT, adv["payload"], "A") == "biohive/zones/A/advertisements"
    assert topics.topic_for(Event.TASK_BID, {}, "C") == "biohive/zones/C/bids"


def test_resource_and_signal_topics_are_keyed():
    assert topics.topic_for(Event.AWARD, {"worker_id": "W7"}) == "biohive/resources/W7/commands"
    assert topics.topic_for(Event.WORKER_STATUS, {"worker_id": "W7"}) == "biohive/resources/W7/status"
    assert topics.topic_for(Event.CONGESTION, {"zone": "C", "aisle": "C-04"}) == "biohive/zones/C/signals/C-04"
    # zone-level congestion and workload must not overwrite each other's retained message
    assert topics.topic_for(Event.CONGESTION, {"zone": "C", "signal": "CONGESTION"}) == "biohive/zones/C/signals/congestion"
    assert topics.topic_for(Event.WORKLOAD_SPIKE, {"zone": "C", "signal": "WORKLOAD_SPIKE"}) == "biohive/zones/C/signals/workload"


def test_qos_and_retain_rules():
    assert topics.qos_for(Event.WORKER_LOCATION) == 0
    assert topics.qos_for(Event.DECISION_RECORD) == 0
    assert topics.qos_for(Event.TASK_RESERVED) == 1           # v2: no QoS 2; ledger CAS + idempotency instead
    assert all(topics.qos_for(e) in (0, 1) for e in Event)
    assert topics.retain_for(Event.ZONE_STATUS) and topics.retain_for(Event.FORECAST_UPDATE)
    assert not topics.retain_for(Event.TASK_BID)


def test_zones_within_radius():
    assert zones_within("C", 1) == [ZoneId.A, ZoneId.D]
    assert set(zones_within("C", 2)) == {ZoneId.A, ZoneId.B, ZoneId.D}


# ---------------------------------------------------------------- state machine v2
def test_created_cannot_jump_to_completed():
    assert not can_transition(TaskState.CREATED, TaskState.COMPLETED)
    with pytest.raises(IllegalTransition):
        assert_transition(TaskState.CREATED, TaskState.COMPLETED)


def test_happy_and_advertised_paths():
    for path in ([TaskState.CREATED, TaskState.AVAILABLE, TaskState.RESERVED, TaskState.ACCEPTED, TaskState.IN_PROGRESS,
                  TaskState.COMPLETED],
                 [TaskState.AVAILABLE, TaskState.ADVERTISED, TaskState.BIDDING, TaskState.RESERVED]):
        for a, b in zip(path, path[1:]):
            assert_transition(a, b)


def test_on_hold_pauses_only_owned_work_and_returns():
    assert can_transition(TaskState.IN_PROGRESS, TaskState.ON_HOLD)
    assert can_transition(TaskState.ACCEPTED, TaskState.ON_HOLD)
    assert not can_transition(TaskState.AVAILABLE, TaskState.ON_HOLD)
    assert can_transition(TaskState.ON_HOLD, TaskState.IN_PROGRESS)
    assert not can_transition(TaskState.ON_HOLD, TaskState.COMPLETED)


def test_final_states_are_terminal_and_cancel_fail_from_any_non_final():
    for s in TaskState:
        for t in TaskState:
            if s in FINAL_STATES:
                assert not can_transition(s, t)
        assert can_transition(s, TaskState.CANCELLED) == (s not in FINAL_STATES)
        assert can_transition(s, TaskState.FAILED) == (s not in FINAL_STATES)
    assert LEASED_STATES == {TaskState.RESERVED, TaskState.ACCEPTED, TaskState.IN_PROGRESS}


def test_every_transition_pair_is_explicitly_legal_or_illegal():
    legal = sum(can_transition(a, b) for a in TaskState for b in TaskState)
    assert legal == 33                     # 17 arrows + CANCELLED/FAILED from 8 non-final states; change deliberately


# ---------------------------------------------------------------- config and cost function
def test_config_defaults_bounds_and_overrides():
    cfg = Config()
    assert cfg["lease_active_s"] == 30.0 and cfg["lease_renew_s"] == 10.0
    with pytest.raises(KeyError):
        Config(overrides={"no_such_key": 1})
    with pytest.raises(ValueError):
        cfg.set("bid_window_s", 99)
    cfg.set("workload_spike", 0.9, scope="C")
    assert cfg.for_zone("C")["workload_spike"] == 0.9 and cfg["workload_spike"] == 0.8
    # rule 14: safety and eligibility parameters are never tunable
    assert not PARAMS["battery_min_for_task"].tunable and not PARAMS["lease_active_s"].tunable


@pytest.mark.parametrize("worker,travel,queue,cong,load,expected", [
    ("W1", 45, 0, 0, 0.20, 67.4),
    ("W2", 15, 60, 0, 0.85, 138.35),
    ("W3", 8, 10, 40, 0.40, 87.6),
    ("W4", 30, 0, 0, 0.10, 50.6),
])
def test_cost_in_seconds_matches_the_spec_example(worker, travel, queue, cong, load, expected):
    c = CostComponents(t_travel=travel, t_queue=queue, t_cong=cong, t_handle=20, load=load)
    cost, terms = cost_seconds(c, Config(), now_sim=0, deadline_sim=120)
    assert cost == pytest.approx(expected, abs=0.01)
    assert terms["late"] == 0


def test_cost_penalises_lateness_and_is_comparable_across_zones():
    cfg = Config()
    on_time = CostComponents(t_travel=50, t_queue=0, t_cong=0, t_handle=20, load=0)
    late = CostComponents(t_travel=150, t_queue=0, t_cong=0, t_handle=20, load=0)
    assert cost_seconds(late, cfg, 0, 100)[1]["late"] == pytest.approx(2.0 * 70)
    assert cost_seconds(on_time, cfg, 0, 100)[0] < cost_seconds(late, cfg, 0, 100)[0]


def test_response_threshold_and_field():
    assert response_probability(0, 0.5) == 0
    assert response_probability(0.5, 0.5) == pytest.approx(0.5)
    assert response_probability(2, 0.5) > 0.9
    assert field_update(1.0, 10, 0.05) == pytest.approx(0.6065, abs=1e-3)


# ---------------------------------------------------------------- Member 1 additions
M1_KEYS = {"lookahead_s": (30.0, True), "advertise_min_gain_s": (10.0, True), "self_select_grace_s": (30.0, False),
           "avg_travel_default_s": (20.0, False), "handle_default_s": (20.0, False), "signals_mode": ("field", False),
           "bandit_enabled": (True, False), "bandit_period_s": (300.0, False), "est_warm_start": (False, False),
           "preempt_cooldown_s": (120.0, False), "preemptive_loans": (True, False), "batching": (True, False)}


def test_member1_config_keys_defaults_and_bounds():
    cfg = Config()
    for k, (default, tunable) in M1_KEYS.items():
        assert cfg[k] == default and PARAMS[k].tunable == tunable, k
    assert (PARAMS["lookahead_s"].low, PARAMS["lookahead_s"].high) == (0.0, 120.0)
    assert (PARAMS["advertise_min_gain_s"].low, PARAMS["advertise_min_gain_s"].high) == (0.0, 60.0)
    with pytest.raises(ValueError):
        cfg.set("lookahead_s", 500.0)
    cfg.set("batching", False)                       # booleans are not range-checked
    assert cfg["batching"] is False


def test_no_safety_or_eligibility_key_is_tunable():
    tunable = set(Config.tunable_keys())
    for k in PARAMS:
        if k.startswith("lease_") or k.startswith("battery_min") or k in (
                "heartbeat_s", "custody_timeout_s", "offline_after_missed", "max_hops", "reassign_limit",
                "yield_occupancy", "quorum_sources", "min_signal_dwell_s", "preempt_cooldown_s",
                "narrow_aisle_capacity"):
            assert k not in tunable, k
    for k in tunable:                                 # every tunable key has bounds for the optimiser
        assert PARAMS[k].low is not None and PARAMS[k].high is not None, k


def test_generated_state_machine_table_matches_transitions():
    from biohive_contracts.state_machine import TRANSITIONS, documented_arrows, markdown_table
    arrows = {(a, b) for a, bs in TRANSITIONS.items() for b in bs}
    assert documented_arrows() == arrows
    table = markdown_table()
    rows = [l for l in table.splitlines() if l.startswith("| ") and not l.startswith("| From") and "---" not in l]
    explicit = {(a, b) for a, b in arrows if b not in (TaskState.CANCELLED, TaskState.FAILED)}
    for a, b in explicit:                              # one row per ordinary arrow
        assert any(r.startswith(f"| {a.value} |") and r.endswith(f"| {b.value} |") for r in rows), (a, b)
    assert len(rows) == len(explicit) + 2              # + "any non-final -> CANCELLED / FAILED"
    assert f"{len(arrows)} legal arrows" in table and len(arrows) == 33


def test_member1_contract_fields_are_optional():
    from biohive_contracts.models import Award, TaskCreated, TaskProgress, WorkerStatusMsg, ZoneStatus
    a = Award(task_id="T", reservation_id="R", worker_id="W1", owner_zone="C", worker_zone="C",
              task=TaskCreated(task_id="T", owner_zone="C", location_id="C-04-R01", graph_node="C-04"))
    assert a.queued is False and a.batch_id is None and a.lease_expires_sim is None
    p = TaskProgress(task_id="T", worker_id="W1", phase="TRAVEL", from_node="C-HUB", duration_s=12.5)
    assert p.duration_s == 12.5
    z = ZoneStatus(zone="C", mode="NORMAL", load=0.1, pending_tasks=0, active_tasks=0, workers_total=5,
                   workers_available=5, sim_time=0)
    assert z.help_given is None and z.help_received is None
    with pytest.raises(Exception):
        TaskProgress(task_id="T", worker_id="W1", phase="WALKING")
