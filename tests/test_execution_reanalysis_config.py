"""Opt-in configuration and fail-closed event budget requirements."""

import pytest
from pydantic import ValidationError

from tradingagents.execution.config import ExecutionConfig

BASE = {
    "limits": {
        "allocated_capital": 10_000,
        "max_position_pct": 10,
        "max_concentration_pct": 25,
        "max_daily_loss_pct": 2,
        "max_orders_per_day": 5,
        "price_band_pct": 1,
        "max_consecutive_failures": 3,
    },
    "universe": ["AAPL"],
    "sizing_mode": "table",
    "rating_weights": {"Buy": 1, "Overweight": 0.5, "Underweight": 0.5},
}
WATCH_BOUNDS = {
    "enabled": True,
    "max_quote_age_seconds": 60,
    "provider_timeout_seconds": 5,
    "failure_notification_threshold": 3,
}


def _config(**overrides):
    return ExecutionConfig.model_validate({**BASE, **overrides})


def test_event_reanalysis_is_disabled_by_default_and_preserves_watch_behavior():
    assert _config().watch is None
    assert _config(watch={}).watch.event_reanalysis is None

    policy = _config(watch={**WATCH_BOUNDS, "event_reanalysis": {}}).watch.event_reanalysis
    assert policy.enabled is False
    assert policy.gap_threshold_pct == 4
    assert policy.cooldown_hours == 4
    assert policy.max_triggered_reanalyses_per_day == 3


def test_enabling_event_reanalysis_requires_the_global_analysis_cap():
    with pytest.raises(ValidationError, match="max_analyses_per_day"):
        _config(watch={**WATCH_BOUNDS, "event_reanalysis": {"enabled": True}})


def test_event_reanalysis_requires_the_watch_to_be_enabled():
    with pytest.raises(ValidationError, match="watch"):
        _config(watch={"event_reanalysis": {"enabled": True}},
                budget={"max_analyses_per_day": 24})


def test_event_reanalysis_accepts_an_explicit_shared_budget():
    policy = _config(
        watch={**WATCH_BOUNDS, "event_reanalysis": {"enabled": True}},
        budget={"max_analyses_per_day": 24},
    ).watch.event_reanalysis

    assert policy.enabled is True


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("gap_threshold_pct", 0),
        ("gap_threshold_pct", 101),
        ("cooldown_hours", 0),
        ("max_triggered_reanalyses_per_day", 0),
    ],
)
def test_event_reanalysis_rejects_invalid_limits(field, value):
    with pytest.raises(ValidationError):
        _config(
            watch={**WATCH_BOUNDS, "event_reanalysis": {field: value}},
        )
