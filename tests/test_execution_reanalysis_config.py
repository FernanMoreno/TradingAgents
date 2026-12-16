"""Review-event configuration and read-compatible legacy migration."""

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


def test_review_events_are_disabled_by_default():
    assert _config().watch is None
    assert _config(watch={}).watch.review_event_policy is None

    policy = _config(watch={**WATCH_BOUNDS, "review_events": {}}).watch.review_event_policy
    assert policy.enabled is False
    assert policy.gap_threshold_pct == 4
    assert policy.cooldown_hours == 4


def test_legacy_reanalysis_key_migrates_without_budget_or_model_settings():
    config = _config(watch={**WATCH_BOUNDS, "event_reanalysis": {"enabled": True}})

    assert config.watch.event_reanalysis.enabled is True
    assert config.watch.review_event_policy.enabled is True
    assert not hasattr(config, "budget")


def test_review_events_require_watch_to_be_enabled():
    with pytest.raises(ValidationError, match="watch"):
        _config(watch={"review_events": {"enabled": True}})


@pytest.mark.parametrize("key", ["budget", "concurrency", "vote_runs", "vote_quorum", "checkpoint_enabled"])
def test_retired_graph_settings_give_migration_direction(key):
    with pytest.raises(ValidationError, match="retired graph settings"):
        _config(**{key: 1})


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("gap_threshold_pct", 0),
        ("gap_threshold_pct", 101),
        ("cooldown_hours", 0),
    ],
)
def test_review_events_reject_invalid_limits(field, value):
    with pytest.raises(ValidationError):
        _config(watch={**WATCH_BOUNDS, "review_events": {field: value}})
