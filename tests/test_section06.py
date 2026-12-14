"""Section 06, Testing Your Solution: the core mechanism (decentralised allocation) in a normal and a stress
scenario, against the simple heuristic baseline (B1 greedy) on the same data. The scenarios, the input and the
metrics are defined in section06.py; `python section06.py` writes the full report to results/section06.md.

Each claim is checked on 5 evaluation seeds. A claim about speed must hold on the mean AND on at least 4 of the
5 seeds, so one lucky seed cannot carry it."""
import math

import pytest

import section06 as s6

SEEDS = list(range(s6.SEED0, s6.SEED0 + 5))
_cache: dict = {}


def one(scenario, controller, seed):
    """Each (scenario, controller, seed) is simulated once per test session."""
    key = (scenario, controller, seed)
    if key not in _cache:
        _cache[key] = s6.run(scenario, controller, seed, keep_sim=True)
    return _cache[key]


def runs(scenario, controller):
    return [one(scenario, controller, k) for k in SEEDS]


def kpi(scenario, controller, key):
    return [r.kpis[key] for r in runs(scenario, controller)]


def mean(xs):
    return sum(xs) / len(xs)


def better_on_most_seeds(scenario, key, lower=True, need=4):
    bio, base = kpi(scenario, "BIOHIVE", key), kpi(scenario, s6.BASELINE, key)
    wins = sum((b < g) if lower else (b > g) for b, g in zip(bio, base))
    return wins >= need, (bio, base)


# ---------------------------------------------------------------- the test itself is sound
@pytest.mark.parametrize("scenario", ["normal", "stress"])
def test_both_controllers_get_exactly_the_same_input(scenario):
    a, b = one(scenario, "BIOHIVE", SEEDS[0]).sim, one(scenario, s6.BASELINE, SEEDS[0]).sim
    q = ("SELECT o.order_id, o.priority, o.arrival_sim, i.sku, i.quantity FROM orders o "
         "JOIN order_items i ON i.order_id = o.order_id ORDER BY o.order_id, i.sku")
    assert a.db.all(q) == b.db.all(q)
    expected = s6.scenario_input(scenario, SEEDS[0])
    assert len({r["order_id"] for r in a.db.all(q)}) == len(expected)
    assert [(r["order_id"], r["arrival_sim"]) for r in a.db.all("SELECT order_id, arrival_sim FROM orders ORDER BY order_id")] \
        == [(o.order_id, o.at_s) for o in expected]


def test_a_run_is_reproducible_from_its_seed():
    again, first = s6.run("normal", "BIOHIVE", SEEDS[0]).kpis, one("normal", "BIOHIVE", SEEDS[0]).kpis
    same = lambda x, y: x == y or (isinstance(x, float) and isinstance(y, float) and math.isnan(x) and math.isnan(y))
    assert again.keys() == first.keys() and all(same(again[k], first[k]) for k in first)


def test_stress_has_30_percent_more_orders_in_the_same_window():
    for k in SEEDS:
        normal, stress = s6.scenario_input("normal", k), s6.scenario_input("stress", k)
        assert len(stress) == math.ceil(1.3 * len(normal)) == 39
    span = lambda sc: mean([s6.scenario_input(sc, k)[-1].at_s for k in SEEDS])
    assert abs(span("stress") - span("normal")) / span("normal") < 0.2


# ---------------------------------------------------------------- 01 normal conditions
@pytest.mark.parametrize("controller", ["BIOHIVE", s6.BASELINE])
def test_normal_every_order_is_completed_safely(controller):
    for r in runs("normal", controller):
        assert r.finished and r.rejected == 0 and r.contract_errors == 0
        assert r.kpis["orders_ready"] == r.kpis["orders"] == 30
        assert r.kpis["invariant_violations"] == 0


def test_normal_orders_finish_faster_than_with_the_greedy_baseline():
    ok, (bio, base) = better_on_most_seeds("normal", "order_time_mean_s")
    assert ok and mean(bio) < mean(base), (bio, base)


def test_normal_workers_travel_less_per_unit_than_with_the_greedy_baseline():
    ok, (bio, base) = better_on_most_seeds("normal", "travel_m_per_unit")
    assert ok and mean(bio) < 0.75 * mean(base), (bio, base)


def test_normal_on_time_rate_is_no_worse_than_the_baselines():
    """Close to 1 for both in this profile: allow 2 points of noise (10 seeds: 0.990 against 0.993, p = 0.67)."""
    assert mean(kpi("normal", "BIOHIVE", "on_time_rate")) >= mean(kpi("normal", s6.BASELINE, "on_time_rate")) - 0.02


# ---------------------------------------------------------------- 02 stress and exceptions
@pytest.mark.parametrize("controller", ["BIOHIVE", s6.BASELINE])
def test_stress_every_order_is_still_completed_safely(controller):
    for r in runs("stress", controller):
        assert r.finished and r.rejected == 0 and r.contract_errors == 0
        assert r.kpis["orders_ready"] == r.kpis["orders"] == 39
        assert r.kpis["invariant_violations"] == 0


@pytest.mark.parametrize("controller", ["BIOHIVE", s6.BASELINE])
def test_stress_the_wrong_stock_record_is_found_and_corrected(controller):
    for r in runs("stress", controller):
        assert r.short_picks_found >= 1              # a picker found a rack short; the ledger adjusted it


def test_stress_short_racks_are_corrected_in_the_ledger():
    sim = one("stress", "BIOHIVE", SEEDS[0]).sim
    adjusted = sim.db.all("SELECT location_id, quantity FROM inventory_transactions WHERE txn_type = 'ADJUST'")
    assert adjusted and {a["location_id"] for a in adjusted} <= set(s6.SHORT_LOCATIONS)
    assert sim.db.scalar("SELECT COUNT(*) FROM inventory WHERE on_hand < 0 OR reserved < 0 OR reserved > on_hand") == 0


@pytest.mark.parametrize("controller", ["BIOHIVE", s6.BASELINE])
def test_stress_nobody_passes_through_the_blocked_aisle(controller):
    for r in runs("stress", controller):
        assert r.through_blocked == [], r.through_blocked


def test_stress_orders_finish_faster_than_with_the_greedy_baseline():
    ok, (bio, base) = better_on_most_seeds("stress", "order_time_mean_s")
    assert ok and mean(bio) < mean(base), (bio, base)


def test_stress_tail_p95_is_lower_than_the_baselines():
    ok, (bio, base) = better_on_most_seeds("stress", "order_time_p95_s")
    assert ok and mean(bio) < mean(base), (bio, base)


def test_stress_slows_bio_hive_down_less_than_the_baseline_in_seconds():
    slow = lambda c: mean(kpi("stress", c, "order_time_mean_s")) - mean(kpi("normal", c, "order_time_mean_s"))
    assert slow("BIOHIVE") < slow(s6.BASELINE), (slow("BIOHIVE"), slow(s6.BASELINE))


# ---------------------------------------------------------------- the report
def test_the_report_records_input_baseline_result_and_metric_for_both_scenarios():
    text = s6.report(SEEDS[:2], runner=one)
    for title in ("01 Normal conditions", "02 Stress and exceptions"):
        section = text.split(f"## {title}")[1].split("## ")[0]
        for field in ("| Input |", "| Baseline |", "| Result |", "| Metric |"):
            assert field in section, (title, field)
        assert "Order cycle time, mean" in section and "B1 greedy" in section
    assert "## Limits" in text
