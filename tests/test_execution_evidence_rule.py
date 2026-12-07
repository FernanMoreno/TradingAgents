"""FR-033: weak or missing evidence reduces or blocks new exposure; sells are never blocked."""

import pytest

from tradingagents.evidence.models import EvidenceSummary
from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.gate import evaluate
from tradingagents.execution.intents import build_intent
from tradingagents.execution.models import BrokerSnapshot
from tradingagents.execution.store import ExecutionStore

LIMITS = {
    "allocated_capital": 10000, "max_position_pct": 10, "max_concentration_pct": 25,
    "max_daily_loss_pct": 2, "max_orders_per_day": 5, "price_band_pct": 1,
    "max_consecutive_failures": 3,
}


def _config(evidence=None):
    data = {"limits": LIMITS, "universe": ["AAPL"], "sizing_mode": "table",
            "rating_weights": {"Buy": 1.0, "Overweight": 0.5, "Underweight": 0.5}}
    if evidence is not None:
        data["evidence"] = evidence
    return ExecutionConfig.model_validate(data)


SNAP = BrokerSnapshot(cash=10000.0, equity=10000.0, positions={"AAPL": 8}, market_open=True,
                      account_mode="paper", position_values={"AAPL": 800.0}, open_orders=[])


def _intent(rating="Buy", config=None):
    snap = SNAP.model_copy(update={"positions": {}, "position_values": {}}) if rating in ("Buy", "Overweight") else SNAP
    return build_intent({"rating": rating}, None, "AAPL", "2026-09-25", "r", config or _config(),
                        snap, 100.0)


def _ev(strength):
    return EvidenceSummary(ticker="AAPL", strength=strength)


@pytest.fixture()
def store(tmp_path):
    return ExecutionStore(tmp_path / "s.db")


@pytest.mark.unit
def test_evidence_defaults_are_conservative():
    ev = _config().evidence
    assert ev.enabled and ev.weak_action == "reduce" and ev.weak_fraction == 0.5
    assert ev.min_independent_sources == 2


@pytest.mark.unit
def test_strong_evidence_keeps_the_size(store):
    result = evaluate(_intent(), SNAP.model_copy(update={"positions": {}, "position_values": {}}), _config(), store,
                      evidence=_ev("strong"))
    assert result.ok and result.intent.qty == 10


@pytest.mark.unit
@pytest.mark.parametrize("strength", ["weak", "none"])
def test_weak_or_missing_evidence_halves_a_buy_by_default(store, strength):
    result = evaluate(_intent(), SNAP.model_copy(update={"positions": {}, "position_values": {}}), _config(), store,
                      evidence=_ev(strength))
    assert result.ok and result.intent.qty == 5


@pytest.mark.unit
def test_block_policy_rejects_a_weak_buy(store):
    cfg = _config({"weak_action": "block"})
    result = evaluate(_intent(config=cfg), SNAP.model_copy(update={"positions": {}, "position_values": {}}), cfg, store,
                      evidence=_ev("weak"))
    assert not result.ok and result.reason == "weak_evidence"


@pytest.mark.unit
def test_buy_without_an_evidence_summary_is_treated_as_none(store):
    result = evaluate(_intent(), SNAP.model_copy(update={"positions": {}, "position_values": {}}), _config(), store)
    assert result.ok and result.intent.qty == 5


@pytest.mark.unit
def test_sells_are_never_reduced_or_blocked_by_evidence(store):
    cfg = _config({"weak_action": "block"})
    result = evaluate(_intent("Sell", cfg), SNAP, cfg, store, evidence=_ev("none"))
    assert result.ok and result.intent.qty == 8


@pytest.mark.unit
def test_disabled_evidence_leaves_size_untouched(store):
    cfg = _config({"enabled": False})
    result = evaluate(_intent(config=cfg), SNAP.model_copy(update={"positions": {}, "position_values": {}}), cfg, store)
    assert result.ok and result.intent.qty == 10


@pytest.mark.unit
def test_reduction_to_zero_is_a_rejection(store):
    cfg = _config({"weak_fraction": 0.05})
    result = evaluate(_intent(config=cfg), SNAP.model_copy(update={"positions": {}, "position_values": {}}), cfg, store,
                      evidence=_ev("weak"))
    assert not result.ok and result.reason == "weak_evidence"


@pytest.mark.unit
@pytest.mark.parametrize("bad", [{"weak_action": "ignore"}, {"weak_fraction": 1.5}, {"surprise": 1}])
def test_invalid_evidence_policy_is_rejected(bad):
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        _config(bad)
