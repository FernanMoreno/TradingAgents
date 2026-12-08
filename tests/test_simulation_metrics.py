import math

import pytest

from tradingagents.evaluation.metrics import annualization_convention, annualized_risk_metrics


@pytest.mark.parametrize(
    ("interval", "asset_type", "expected"),
    [
        ("1d", "stock", 252.0),
        ("5m", "stock", 252.0 * 78),
        ("1h", "stock", 252.0 * 6.5),
        ("5d", "stock", 252.0 / 5),
        ("1wk", "stock", 52.0),
        ("1mo", "fund", 12.0),
        ("3mo", "stock", 4.0),
        ("1d", "crypto", 365.0),
    ],
)
def test_annualization_convention_matches_interval_and_asset_type(interval, asset_type, expected):
    convention = annualization_convention([interval], [asset_type])

    assert convention.periods_per_year == expected
    assert interval in convention.description


@pytest.mark.parametrize(
    ("intervals", "asset_types", "reason"),
    [
        ([None], ["stock"], "missing interval metadata"),
        (["1d", "5m"], ["stock"], "mixed intervals"),
        (["1m"], ["crypto"], "unsupported interval/asset combination"),
        (["1d"], ["unknown_asset"], "unsupported interval/asset combination"),
    ],
)
def test_annualization_is_unavailable_for_unsupported_series(intervals, asset_types, reason):
    convention = annualization_convention(intervals, asset_types)

    assert convention.periods_per_year is None
    assert reason in convention.reason


def test_annualization_accepts_one_shot_interval_iterables():
    convention = annualization_convention(iter(["1d"]), ["stock"])

    assert convention.periods_per_year == 252.0


def test_annualized_risk_metrics_uses_the_resolved_periods_per_year():
    returns = [(-1.0 if index % 2 else 1.0) / 100 for index in range(20)]
    sample_std = math.sqrt(sum((value - sum(returns) / len(returns)) ** 2 for value in returns) / 19)

    metrics = annualized_risk_metrics(returns, periods_per_year=78_624)

    assert metrics.annualized_volatility_pct == pytest.approx(sample_std * math.sqrt(78_624) * 100)
    assert metrics.sharpe_ratio == pytest.approx(
        (sum(returns) / len(returns)) / sample_std * math.sqrt(78_624)
    )
    assert metrics.reason is None


def test_annualized_risk_metrics_withholds_unsupported_or_short_series():
    short = annualized_risk_metrics([0.01, -0.01], periods_per_year=252)
    unsupported = annualized_risk_metrics([0.01] * 25, periods_per_year=None)

    assert short.annualized_volatility_pct is None
    assert "fewer than 20" in short.reason
    assert unsupported.sharpe_ratio is None
    assert "unavailable" in unsupported.reason
