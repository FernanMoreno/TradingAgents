"""Explicit protection configuration and bounded numeric stop suggestions."""
import math

import pytest
from pydantic import ValidationError

from tests.test_paper_evaluation import _config
from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.intents import build_intent

POLICY = {"enabled": True, "max_loss_per_position_pct": 5, "pass_interval_seconds": 15,
          "confirmation_timeout_seconds": 5, "entry_expiry_minutes_before_close": 45}


def test_protection_policy_is_explicit_and_legacy_paper_remains_visible():
    assert _config().protection is None
    policy = _config(protection=POLICY).protection
    assert policy.enabled and policy.max_loss_per_position_pct == 5


@pytest.mark.parametrize('field', list(POLICY)[1:])
def test_enabled_policy_has_no_hidden_safety_defaults(field):
    values = dict(POLICY)
    del values[field]
    with pytest.raises(ValidationError):
        _config(protection=values)


@pytest.mark.parametrize('value', [0, -1, 100, math.inf, math.nan])
def test_loss_limit_is_finite_and_strictly_below_full_position_loss(value):
    with pytest.raises(ValidationError):
        _config(protection={**POLICY, 'max_loss_per_position_pct': value})


def test_confirmation_timeout_fits_maintenance_interval():
    with pytest.raises(ValidationError):
        _config(protection={**POLICY, 'confirmation_timeout_seconds': 20})


@pytest.mark.parametrize('suggested,expected', [(None, 95.95), (90, 95.95), (98, 98),
                                                (math.nan, 95.95), (math.inf, 95.95),
                                                (True, 95.95), ('98', 95.95), (100.999, 95.95)])
def test_numeric_trader_stop_can_only_tighten_explicit_loss_bound(suggested, expected):
    config = _config(protection=POLICY)
    snapshot = FakeBroker(10000, 10000).snapshot()
    intent = build_intent({'rating': 'Buy'}, {'stop_loss': suggested}, 'AAPL',
                          '2026-09-30', 'r', config, snapshot, 100)
    assert intent.stop_loss_price == expected
    assert intent.stop_loss_price >= intent.limit_price * .95


def test_enabled_stop_ignores_suggestion_at_or_above_entry_limit():
    intent = build_intent({'rating': 'Buy'}, {'stop_loss': 101}, 'AAPL', '2026-09-30',
                          'r', _config(protection=POLICY), FakeBroker(10000, 10000).snapshot(), 100)
    assert intent.stop_loss_price == 95.95
