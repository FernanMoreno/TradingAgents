"""Validated opt-in watch settings and explicit bounds."""

import math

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

REQUIRED_BOUNDS = {
    "max_quote_age_seconds": 60,
    "provider_timeout_seconds": 5,
    "failure_notification_threshold": 3,
}


def _config(**overrides):
    return ExecutionConfig.model_validate({**BASE, **overrides})


def test_watch_is_opt_in_and_disabled_section_needs_no_provider_bounds():
    assert _config().watch is None

    policy = _config(watch={}).watch
    assert policy.enabled is False


def test_enabled_watch_uses_five_minute_eight_percent_block_and_notify_defaults():
    policy = _config(watch={"enabled": True, **REQUIRED_BOUNDS}).watch

    assert policy.enabled is True
    assert policy.interval_seconds == 300
    assert policy.max_loss_per_position_pct == 8
    assert policy.position_action == "block"
    assert policy.max_quote_age_seconds == 60
    assert policy.provider_timeout_seconds == 5
    assert policy.failure_notification_threshold == 3
    assert policy.spy_drop_pct is None
    assert policy.vix_high is None


@pytest.mark.parametrize("missing", list(REQUIRED_BOUNDS))
def test_enabled_watch_requires_explicit_freshness_timeout_and_failure_bounds(missing):
    values = dict(REQUIRED_BOUNDS)
    del values[missing]

    with pytest.raises(ValidationError):
        _config(watch={"enabled": True, **values})


@pytest.mark.parametrize("field,value", [
    ("max_quote_age_seconds", 0),
    ("max_quote_age_seconds", math.inf),
    ("provider_timeout_seconds", 0),
    ("provider_timeout_seconds", math.nan),
    ("failure_notification_threshold", 0),
])
def test_enabled_watch_rejects_nonpositive_or_nonfinite_required_bounds(field, value):
    with pytest.raises(ValidationError):
        _config(watch={"enabled": True, **(REQUIRED_BOUNDS | {field: value})})


def test_watch_market_thresholds_are_independently_optional_and_explicit():
    policy = _config(watch={"enabled": True, **REQUIRED_BOUNDS,
                            "spy_drop_pct": 2.5, "vix_high": 35}).watch

    assert policy.spy_drop_pct == 2.5
    assert policy.vix_high == 35


@pytest.mark.parametrize("action", ["reduce", "partial_reduce", "sell_fraction"])
def test_watch_rejects_unsupported_partial_position_reduction(action):
    with pytest.raises(ValidationError):
        _config(watch={"enabled": True, **REQUIRED_BOUNDS, "position_action": action})


@pytest.mark.parametrize("action", ["notify", "block", "close"])
def test_watch_accepts_only_supported_position_actions(action):
    policy = _config(watch={"enabled": True, **REQUIRED_BOUNDS,
                            "position_action": action}).watch

    assert policy.position_action == action
