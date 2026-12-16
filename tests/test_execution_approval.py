"""Dynamic approval policy (US2): modes, rules, runtime reload, fail-safe defaults."""

import os
import time

import pytest

from tradingagents.execution.approval import ApprovalPolicy, PolicyStore, needs_approval
from tradingagents.execution.config import HardLimits
from tradingagents.execution.models import OrderIntent, OrderSide

LIMITS = HardLimits(allocated_capital=10000, max_position_pct=10, max_concentration_pct=25,
                    max_daily_loss_pct=2, max_orders_per_day=5, price_band_pct=1,
                    max_consecutive_failures=3)


def _intent(qty=5, price=100.0, side=OrderSide.BUY, mode="paper"):
    return OrderIntent(intent_id="i", client_order_id="c", run_id="r", ticker="AAPL",
                       trade_date="2026-09-28", side=side, qty=qty, limit_price=price,
                       reference_price=price, rating="Buy", sizing_source="table", mode=mode)


@pytest.mark.unit
def test_default_policy_is_manual():
    assert ApprovalPolicy().mode == "manual"
    assert needs_approval(_intent(), "strong", ApprovalPolicy(), LIMITS) == (True, "manual_mode")


@pytest.mark.unit
def test_auto_mode_never_asks_in_paper():
    assert needs_approval(_intent(), "none", ApprovalPolicy(mode="auto"), LIMITS) == (False, "auto_mode")


@pytest.mark.unit
def test_live_always_needs_approval_even_in_auto():
    needed, reason = needs_approval(_intent(mode="live"), "strong", ApprovalPolicy(mode="auto"), LIMITS)
    assert needed and reason == "live_account"


def test_live_auto_requires_separate_account_opt_in_and_policy_bounds():
    policy = ApprovalPolicy(
        mode="auto", allow_live_auto=True, max_auto_notional=600, max_auto_pct=10,
        require_on_weak_evidence=True,
    )
    verified = _intent(qty=5, mode="live").model_copy(update={"vote_agreement": 1.0})
    assert needs_approval(verified, "strong", policy, LIMITS) == (False, "auto_mode")
    assert needs_approval(_intent(qty=7, mode="live"), "strong", policy, LIMITS) == (True, "above_notional")
    assert needs_approval(_intent(qty=5, mode="live"), "weak", policy, LIMITS) == (True, "weak_evidence")


def test_live_rules_still_require_the_explicit_auto_switch():
    policy = ApprovalPolicy(mode="rules", max_auto_notional=1000, max_auto_pct=10)
    assert needs_approval(_intent(mode="live"), "strong", policy, LIMITS) == (True, "live_account")


@pytest.mark.unit
def test_rules_small_strong_buy_goes_through():
    policy = ApprovalPolicy(
        mode="rules", max_auto_notional=1000, max_auto_pct=5, min_auto_agreement=0,
    )
    assert needs_approval(_intent(qty=5), "strong", policy, LIMITS) == (False, "within_rules")


@pytest.mark.unit
def test_rules_large_order_needs_approval_by_notional_and_pct():
    policy = ApprovalPolicy(
        mode="rules", max_auto_notional=400, max_auto_pct=50, min_auto_agreement=0,
    )
    assert needs_approval(_intent(qty=5), "strong", policy, LIMITS) == (True, "above_notional")
    policy = ApprovalPolicy(
        mode="rules", max_auto_notional=10000, max_auto_pct=4, min_auto_agreement=0,
    )
    assert needs_approval(_intent(qty=5), "strong", policy, LIMITS) == (True, "above_pct")


@pytest.mark.unit
def test_rules_weak_evidence_buy_needs_approval_but_sells_do_not():
    policy = ApprovalPolicy(
        mode="rules", max_auto_notional=10000, max_auto_pct=100, min_auto_agreement=0,
    )
    assert needs_approval(_intent(), "weak", policy, LIMITS) == (True, "weak_evidence")
    assert needs_approval(_intent(side=OrderSide.SELL), "none", policy, LIMITS)[0] is False


@pytest.mark.unit
def test_positive_consensus_threshold_blocks_auto_without_verified_votes():
    policy = ApprovalPolicy(mode="rules", min_auto_agreement=0.75)
    assert needs_approval(_intent(), "strong", policy, LIMITS) == (True, "weak_consensus")


@pytest.mark.unit
@pytest.mark.parametrize("bad", [{"mode": "yolo"}, {"expiry_minutes": 0}, {"max_auto_pct": 150},
                                 {"surprise": 1}])
def test_invalid_policy_values_are_rejected(bad):
    from pydantic import ValidationError
    with pytest.raises(ValidationError):
        ApprovalPolicy.model_validate(bad)


# --- runtime reload ------------------------------------------------------------------


def _touch_later(path):
    later = time.time() + 5
    os.utime(path, (later, later))


@pytest.mark.unit
def test_missing_file_means_manual(tmp_path):
    store = PolicyStore(tmp_path / "approval_policy.yaml")
    assert store.current().mode == "manual"


@pytest.mark.unit
def test_policy_change_is_picked_up_without_restart(tmp_path):
    path = tmp_path / "approval_policy.yaml"
    path.write_text("mode: manual\n", encoding="utf-8")
    store = PolicyStore(path)
    assert store.current().mode == "manual"
    path.write_text("mode: auto\n", encoding="utf-8")
    _touch_later(path)
    assert store.current().mode == "auto"


@pytest.mark.unit
def test_invalid_edit_keeps_last_valid_policy_and_reports_it(tmp_path):
    path = tmp_path / "approval_policy.yaml"
    path.write_text("mode: rules\nmax_auto_notional: 500\n", encoding="utf-8")
    store = PolicyStore(path)
    first = store.current()
    path.write_text("mode: [broken\n", encoding="utf-8")
    _touch_later(path)
    assert store.current() == first
    assert store.last_error


@pytest.mark.unit
def test_save_is_atomic_and_round_trips(tmp_path):
    store = PolicyStore(tmp_path / "approval_policy.yaml")
    store.save(ApprovalPolicy(mode="rules", max_auto_notional=750))
    reloaded = PolicyStore(tmp_path / "approval_policy.yaml").current()
    assert reloaded.mode == "rules" and reloaded.max_auto_notional == 750
    assert not list(tmp_path.glob("*.tmp"))


@pytest.mark.unit
def test_hash_changes_with_content():
    assert ApprovalPolicy(mode="auto").hash() != ApprovalPolicy(mode="manual").hash()
