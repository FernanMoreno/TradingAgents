"""Confidence intervals behind the go-live criteria (spec 039)."""

import pytest

from tradingagents.execution.evaluation_stats import Interval, mean_interval, wilson_interval


@pytest.mark.unit
def test_wilson_lower_bound_of_40_decisions_at_55_percent_is_far_below_55():
    interval = wilson_interval(22, 40, 0.90)
    assert interval.point == pytest.approx(55.0)
    assert interval.low == pytest.approx(42.2, abs=0.3)
    assert interval.high == pytest.approx(67.2, abs=0.3)
    assert interval.reason is None and interval.n == 40


@pytest.mark.unit
def test_wilson_lower_bound_of_400_decisions_at_60_percent_clears_55():
    interval = wilson_interval(240, 400, 0.90)
    assert interval.low == pytest.approx(55.9, abs=0.3)
    assert interval.low > 55


@pytest.mark.unit
def test_wilson_all_hits_stays_below_100():
    interval = wilson_interval(20, 20, 0.90)
    assert interval.point == 100.0 and 80 < interval.low < 100


@pytest.mark.unit
@pytest.mark.parametrize("hits,n", [(0, 0), (3, 4)])
def test_wilson_is_unavailable_below_five_decisions(hits, n):
    interval = wilson_interval(hits, n, 0.90)
    assert interval.low is None and interval.high is None
    assert "fewer than 5" in interval.reason
    assert interval.n == n


@pytest.mark.unit
@pytest.mark.parametrize("n,expected", [(5, 2.132), (10, 1.833), (20, 1.729), (100, 1.660)])
def test_mean_interval_uses_the_student_t_quantile(n, expected):
    # alternating +1/-1 around 0.5: sample sd is known, so half-width exposes the quantile
    values = [1.5 if i % 2 else -0.5 for i in range(n)]
    interval = mean_interval(values, 0.90)
    mean = sum(values) / n
    sd = (sum((v - mean) ** 2 for v in values) / (n - 1)) ** 0.5
    quantile = (interval.high - interval.point) / (sd / n ** 0.5)
    assert quantile == pytest.approx(expected, abs=0.01)
    assert interval.low == pytest.approx(2 * interval.point - interval.high)


@pytest.mark.unit
def test_mean_interval_with_zero_variance_is_unavailable():
    interval = mean_interval([0.5] * 10, 0.90)
    assert interval.low is None and "zero variance" in interval.reason


@pytest.mark.unit
def test_mean_interval_with_too_few_values_is_unavailable():
    interval = mean_interval([1.0, 2.0, 3.0, 4.0], 0.90)
    assert interval.low is None and "fewer than 5" in interval.reason


@pytest.mark.unit
def test_mean_interval_rejects_non_finite_values():
    interval = mean_interval([1.0, 2.0, float("nan"), 4.0, 5.0, 6.0], 0.90)
    assert interval.low is None and "non-finite" in interval.reason


@pytest.mark.unit
def test_interval_is_a_plain_value_object():
    assert Interval(n=0, point=None, low=None, high=None, confidence_level=0.9, reason="x").reason == "x"


# --- shared benchmark rule (spec 039) ----------------------------------------------------------


@pytest.mark.unit
def test_resolve_benchmark_matches_the_graph_rule():
    from tradingagents.dataflows.symbol_utils import resolve_benchmark

    mapping = {".L": "^FTSE", "": "SPY"}
    assert resolve_benchmark("VOD.L", None, mapping) == "^FTSE"
    assert resolve_benchmark("vod.l", None, mapping) == "^FTSE"
    assert resolve_benchmark("AAPL", None, mapping) == "SPY"
    assert resolve_benchmark("BRK.B", None, mapping) == "SPY"
    assert resolve_benchmark("VOD.L", "QQQ", mapping) == "QQQ"
    assert resolve_benchmark("AAPL", None, {}) == "SPY"
