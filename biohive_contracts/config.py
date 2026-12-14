"""Configuration keys, defaults, bounds and tunable flags (spec v2.0 §15, component 19).

All values are STARTING POINTS for tuning, not validated figures. All durations are sim seconds.

    cfg = Config()                       # default profile
    cfg = Config(overrides={"bid_window_s": 3})
    cfg["lease_active_s"]                # 30.0
    cfg.for_zone("C")["workload_spike"]  # per-zone override if set, else global
    cfg.tunable_keys()                   # what Optuna (component 27) may search

Learning never changes safety parameters or eligibility rules (rule 14): those keys are not tunable.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable, Optional


@dataclass(frozen=True)
class Param:
    default: Any
    tunable: bool = False
    low: Optional[float] = None
    high: Optional[float] = None
    note: str = ""


PARAMS: dict[str, Param] = {
    # ---- timing
    "tick_s": Param(1.0, note="decision tick"),
    "heartbeat_s": Param(5.0),
    "offline_after_missed": Param(3),
    "lease_reserved_s": Param(10.0),
    "lease_active_s": Param(30.0, note="ACCEPTED / IN_PROGRESS lease"),
    "lease_renew_s": Param(10.0),
    "bid_window_s": Param(2.0, True, 1.0, 5.0),
    "hold_extra_s": Param(1.0, note="hold_until = window end + this"),
    "zone_status_s": Param(1.0, note="ZONE_STATUS / FORECAST_UPDATE rate"),
    "status_change_delta": Param(0.1, note="publish ZONE_STATUS at once when load moves by more than this (Z4)"),
    "forecast_write_s": Param(10.0, note="write FORECAST rows to the forecasts table (Z4)"),
    "snapshot_s": Param(30.0, note="agent snapshot period (25 R3)"),
    # ---- cooperation (07)
    "max_open_bids_per_worker": Param(1),
    "max_hops": Param(2),
    "max_ads_per_tick": Param(5, True, 1, 10),
    "reassign_limit": Param(3),
    "advertise_margin_s": Param(30.0, True, 0.0, 120.0, "advertise if predicted finish > deadline - margin"),
    "advertise_margins_bandit": Param((15.0, 30.0, 60.0), note="bandit arms (online layer 2)"),
    "bandit_epsilon": Param(0.1),
    "bandit_enabled": Param(True, note="online advertise-margin bandit (07 A4)"),
    "bandit_period_s": Param(300.0, note="one bandit round"),
    "bandit_msg_weight": Param(0.1, note="reward = on-time share - weight x messages per completed task"),
    "advertise_gain_check": Param(True, note="advertise a late task only if neighbours are expected to help (07 A3)"),
    "advertise_min_gain_s": Param(10.0, True, 0.0, 60.0, "expected remote finish must beat local by this"),
    "advertise_min_p_bid": Param(0.2, note="minimum chance that some neighbour bids"),
    "lookahead_s": Param(30.0, True, 0.0, 120.0, "busy workers free within this are candidates (07 A1)"),
    "batching": Param(True, note="batch compatible tasks and sequence picks (07 A2)"),
    "batch_max_tasks": Param(8, note="cap batch size (2-opt is O(n^2))"),
    "two_opt_max_passes": Param(50),
    "preemption": Param(True, note="URGENT may pre-empt not-started LOW / NORMAL work (07 G, Z3)"),
    "preempt_cooldown_s": Param(120.0, note="at most one pre-emption per worker in this window"),
    "exclude_decline_s": Param(60.0, note="a worker that DECLINEd is excluded from that task this long (A7)"),
    "escalate_retry_s": Param(60.0, note="an escalated task may escalate again after this"),
    "self_select_grace_s": Param(30.0, note="zones leave self-select work to idle resources this long (07 E)"),
    "self_select_rate": Param(0.2, note="per-second scale of the response-threshold probability"),
    "preemptive_loans": Param(True, note="lend idle workers ahead of a forecast spike (10.1, L6)"),
    "loan_check_s": Param(10.0),
    "loan_max_s": Param(600.0),
    "loan_offer_below": Param(0.5, True, 0.2, 0.8),
    "loan_request_above": Param(0.9, True, 0.6, 1.5),
    # ---- cost function in seconds (07 B)
    "T_ref_s": Param(60.0),
    "lambda_late": Param(2.0, True, 0.0, 10.0),
    "lambda_load": Param(1.0, True, 0.0, 5.0),
    "lambda_cap": Param(1.0, True, 0.0, 5.0),
    "lambda_batt": Param(0.5, True, 0.0, 5.0),
    # ---- signals (06)
    "congestion_activate": Param(0.85, True, 0.6, 0.95),
    "congestion_recover": Param(0.60, True, 0.3, 0.8),
    "workload_spike": Param(0.80, True, 0.5, 1.2),
    "workload_recover": Param(0.65, True, 0.3, 1.0),
    "pending_spike": Param(10, True, 3, 30),
    "zone_load_max": Param(1.2, note="refuse new work above"),
    "min_signal_dwell_s": Param(10.0),
    "signal_refresh_s": Param(5.0),
    "signals_mode": Param("field", note="field | threshold (spec 16.4 ablation: raw occupancy, no decay)"),
    "signal_source_window_s": Param(30.0, note="a source kind counts if it deposited within this window (S1)"),
    "field_w_delay": Param(0.3, note="deposit weight of delayed / long-waiting tasks in an aisle (S1)"),
    "field_w_yield": Param(0.3, note="deposit weight of movers that had to wait to enter an aisle (S1)"),
    "field_yield_gain": Param(2.0, note="yield evidence = min(1, gain x yields in the window / aisle capacity) (S1)"),
    "stock_belief_half_life_s": Param(60.0, note="confidence half-life of the stock:<sku>@<zone> belief (S4)"),
    "wait_target_s": Param(60.0, note="a task waiting longer than this is evidence of congestion"),
    "low_stock_hysteresis": Param(1.5, note="LOW_STOCK clears at this x reorder_min (S4)"),
    "stock_check_s": Param(5.0),
    "field_decay_k": Param(0.05, True, 0.01, 0.3, "per second"),
    "quorum_sources": Param(2),
    "signal_ttl_s": Param(60.0),
    "zone_load_horizon_s": Param(300.0),
    # ---- movement (08)
    "route_alpha": Param(1.0, True, 0.5, 2.0),
    "route_beta": Param(1.0, True, 0.0, 5.0),
    "route_gamma": Param(2.0, True, 0.0, 10.0),
    "congestion_edge_penalty": Param(1.5, True, 0.0, 5.0, "edge weight x (1 + penalty) when congested"),
    "reservation_horizon_s": Param(20.0, note="movers book aisle slots this far ahead (space-time reservations)"),
    "replan_threshold": Param(0.15, True, 0.05, 0.5),
    "deadlock_backoff_s": Param(3.0),
    "stop_escalate_s": Param(10.0),
    "narrow_aisle_capacity": Param(1, note="movers allowed in a narrow aisle at once (safety: never tunable)"),
    "movement_refresh_s": Param(3.0, note="a mover waiting at an aisle re-reads the reservations after this"),
    "movement_neighbors_k": Param(7, note="movement intents are used from the k nearest movers"),
    # ---- packing and dispatch (23, stub)
    "pack_stations": Param(2, note="one packing station per zone pair"),
    "pack_time_s": Param(10.0, note="fixed packing time per order; 0 = ready as soon as the picks are done"),
    "dispatch_after_s": Param(60.0, note="a ready order leaves the staging area this long after packing"),
    # ---- recovery (12)
    "custody_timeout_s": Param(30.0),
    "inbox_high_water": Param(500),
    # ---- resources (26)
    "battery_min_for_task": Param(0.25),
    "battery_opportunity_charge": Param(0.60),
    "battery_drain_per_m": Param(0.0005),
    "battery_charge_per_s": Param(0.005),
    "human_accept_delay_s": Param(1.0),
    "worker_speed_mps": Param(1.2),
    "amr_speed_mps": Param(1.5),
    "yield_occupancy": Param(0.9, note="a mover waits before entering an aisle this full (08 hook for S1)"),
    "yield_wait_s": Param(2.0),
    # ---- batching (07 F)
    "batch_max_deadline_spread_s": Param(120.0, True, 30.0, 600.0),
    "tote_capacity_units": Param(20),
    # ---- prediction and learning (10, 27)
    "forecast_alpha": Param(0.3, True, 0.05, 0.9),
    "forecast_model": Param("queue", note="queue (fluid queue, 7.4) | linear (v2.0 reference formula)"),
    "forecast_bin_s": Param(10.0, note="arrival bins for the queue / seasonal forecast"),
    "season_min_corr": Param(0.5, note="seasonal forecast only if autocorrelation at the period exceeds this"),
    "season_max_period_s": Param(600.0),
    "avg_travel_default_s": Param(20.0, note="mean one-way travel per task until learned"),
    "handle_default_s": Param(20.0, note="handling time until learned"),
    "est_min_n": Param(2, note="observations before a learned estimate replaces the default"),
    "eta_overhead_min_n": Param(10, note="completions before the learned ETA overhead corrects predictions"),
    "est_flush_s": Param(60.0),
    "est_warm_start": Param(False, note="load estimators saved by an earlier run"),
    "theta_audit_delta": Param(0.1, note="log a threshold change to the online-change registry when it moves this much"),
    "theta_learn": Param(0.1),
    "theta_forget": Param(0.01),
    "theta_min": Param(0.1),
    "theta_max": Param(1.0),
    "replen_critical_cover_min": Param(15.0),
    # ---- layout (01, M2): "loops" adds cross-aisles so congestion can change routes (spec 16.4)
    "layout": Param("star", note="star | loops"),
    # ---- distributed mode
    "distributed_max_speed": Param(10.0),
}


class Config:
    def __init__(self, overrides: Optional[dict] = None, zone_overrides: Optional[dict] = None,
                 profile: str = "default", version: int = 1):
        unknown = set(overrides or {}) - set(PARAMS)
        if unknown:
            raise KeyError(f"unknown config keys: {sorted(unknown)}")
        self.profile, self.version = profile, version
        self._v = {k: p.default for k, p in PARAMS.items()}
        self._v.update(overrides or {})
        self._zone = {z: dict(v) for z, v in (zone_overrides or {}).items()}

    def __getitem__(self, key: str) -> Any:
        return self._v[key]

    def get(self, key: str, default: Any = None) -> Any:
        return self._v.get(key, default)

    def set(self, key: str, value: Any, scope: str = "global") -> None:
        if key not in PARAMS:
            raise KeyError(key)
        p = PARAMS[key]
        if p.low is not None and isinstance(value, (int, float)) and not isinstance(value, bool) \
                and not (p.low <= value <= p.high):
            raise ValueError(f"{key}={value} outside bounds [{p.low}, {p.high}]")
        if scope == "global":
            self._v[key] = value
        else:
            self._zone.setdefault(scope, {})[key] = value
        self.version += 1

    def for_zone(self, zone: str) -> dict:
        return {**self._v, **self._zone.get(str(zone), {})}

    def as_dict(self) -> dict:
        return dict(self._v)

    @staticmethod
    def tunable_keys() -> list[str]:
        return [k for k, p in PARAMS.items() if p.tunable]

    def rows(self) -> Iterable[tuple]:
        """(key, scope, value, profile, version, low, high) rows for the config table."""
        for k, v in self._v.items():
            p = PARAMS[k]
            yield (k, "global", repr(v), self.profile, self.version, p.low, p.high)
        for z, kv in self._zone.items():
            for k, v in kv.items():
                p = PARAMS[k]
                yield (k, z, repr(v), self.profile, self.version, p.low, p.high)
