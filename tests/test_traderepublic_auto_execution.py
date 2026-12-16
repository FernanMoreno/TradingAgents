from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from tradingagents.execution.approval import ApprovalPolicy
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.broker.traderepublic.service import TradeRepublicService
from tradingagents.execution.mandate import AgentMandate
from tradingagents.execution.models import (
    IntentState,
    OrderIntent,
    OrderSide,
    ProtectionCapabilities,
)
from tradingagents.execution.store import ExecutionStore


class _PolicyStore:
    def __init__(self, policy):
        self.policy = policy

    def current(self):
        return self.policy


class _Broker:
    def snapshot(self):
        return SimpleNamespace(account_key="test-account", account_mode="live")

    @staticmethod
    def capabilities():
        return ProtectionCapabilities(position_stops=True)


def _intent(*, vote_agreement=None):
    return OrderIntent(
        intent_id="intent-auto-test",
        client_order_id="client-auto-test",
        run_id="run-auto-test",
        ticker="SAP",
        instrument_isin="DE0007164600",
        exchange_id="LSX",
        trade_date="2026-01-08",
        side=OrderSide.BUY,
        qty=1,
        order_type="limit",
        limit_price=100,
        reference_price=100,
        rating="Buy",
        sizing_source="explicit_order_request",
        mode="live",
        vote_agreement=vote_agreement,
    )


def _service(tmp_path, policy, *, vote_agreement=None):
    store = ExecutionStore(tmp_path / "state.db")
    now = datetime.now(timezone.utc)
    mandate = AgentMandate.model_validate({
        "mandate_id": "mandate-auto-test", "environment": "live",
        "account_scope": "test-account",
        "universe": [{"isin": "DE0007164600", "exchange_id": "LSX", "currency": "EUR"}],
        "tier": "live_auto_bounded", "max_orders_per_session": 5,
        "max_notional_per_session": 500,
        "valid_from": now - timedelta(minutes=1),
        "valid_until": now + timedelta(hours=1),
        "max_wait_seconds": 20, "max_session_minutes": 60,
    })
    store.save_agent_mandate(mandate)
    as_of = (now - timedelta(seconds=1)).isoformat()
    store.append_decision_record("account", "test-account", "live", {
        "decision_id": "decision-auto-test", "as_of": as_of, "created_at": now.isoformat(),
        "action": "buy",
        "instruments": [{"isin": "DE0007164600", "exchange_id": "LSX"}],
    })
    service = TradeRepublicService(
        broker=_Broker(),
        config=SimpleNamespace(
            allow_live=True,
            go_live=object(),
            protection=SimpleNamespace(enabled=True, entry_protection_mode="post_fill"),
            limits=SimpleNamespace(allocated_capital=10_000),
        ),
        store=store,
        audit=AuditLog(store),
        policy_store=_PolicyStore(policy),
        operator_tier="live_auto_bounded",
        live_report_provider=lambda *_args: SimpleNamespace(
            passed=True, fingerprint="paper-readiness-fingerprint",
        ),
    )
    service.preview_order = lambda **_kwargs: {
        "gate": {"ok": True}, "intent": _intent(vote_agreement=vote_agreement).model_dump(mode="json"),
    }
    return service, mandate.mandate_id


def _capture_runner(monkeypatch, calls):
    def submit(intent, _config, _broker, _store, _audit, **kwargs):
        calls.append(kwargs)
        return SimpleNamespace(intent=intent, state=IntentState.SUBMITTED, reason="accepted")

    monkeypatch.setattr("tradingagents.execution.runner.submit_prepared_intent", submit)


def test_authorized_live_auto_uses_shared_receipt_and_final_runner(tmp_path, monkeypatch):
    policy = ApprovalPolicy(
        mode="auto", allow_live_auto=True, max_auto_notional=600,
        max_auto_pct=100, require_on_weak_evidence=False,
    )
    service, mandate_id = _service(tmp_path, policy, vote_agreement=1.0)
    calls = []
    _capture_runner(monkeypatch, calls)
    monkeypatch.setenv("TRADINGAGENTS_EXEC_MODE", "live")
    monkeypatch.setenv("TRADINGAGENTS_LIVE_CONFIRM", "I accept real-money trading")

    result = service.request_order(
        isin="DE0007164600", exchange_id="LSX", side="buy", quantity=1,
        order_type="limit", limit_price=100,
        mandate_id=mandate_id, decision_id="decision-auto-test",
        client_request_id="request-auto-test",
    )

    assert result["state"] == "submitted"
    assert calls[0]["approval"].hash() == policy.hash()
    assert calls[0]["live_authorization"].evaluation_fingerprint == "paper-readiness-fingerprint"
    assert calls[0]["live_authorization"].policy_hash == policy.hash()


def test_eligible_live_auto_fails_closed_without_confirmation(tmp_path, monkeypatch):
    policy = ApprovalPolicy(
        mode="auto", allow_live_auto=True, max_auto_notional=600,
        max_auto_pct=100, require_on_weak_evidence=False,
    )
    service, mandate_id = _service(tmp_path, policy, vote_agreement=1.0)
    calls = []
    _capture_runner(monkeypatch, calls)
    monkeypatch.setenv("TRADINGAGENTS_EXEC_MODE", "live")
    monkeypatch.delenv("TRADINGAGENTS_LIVE_CONFIRM", raising=False)

    result = service.request_order(
        isin="DE0007164600", exchange_id="LSX", side="buy", quantity=1,
        order_type="limit", limit_price=100,
        mandate_id=mandate_id, decision_id="decision-auto-test",
        client_request_id="request-auto-test",
    )

    assert result["state"] == "rejected_by_live_gate"
    assert result["reason"] == "confirmation_required"
    assert calls == []


def test_missing_consensus_blocks_live_auto_without_authorization(tmp_path, monkeypatch):
    policy = ApprovalPolicy(
        mode="auto", allow_live_auto=True, max_auto_notional=600,
        max_auto_pct=100, require_on_weak_evidence=False,
    )
    service, mandate_id = _service(tmp_path, policy)
    calls = []
    _capture_runner(monkeypatch, calls)
    monkeypatch.setenv("TRADINGAGENTS_EXEC_MODE", "live")
    monkeypatch.delenv("TRADINGAGENTS_LIVE_CONFIRM", raising=False)

    result = service.request_order(
        isin="DE0007164600", exchange_id="LSX", side="buy", quantity=1,
        order_type="limit", limit_price=100,
        mandate_id=mandate_id, decision_id="decision-auto-test",
        client_request_id="request-auto-test",
    )

    assert result["state"] == "rejected_by_live_gate"
    assert result["reason"] == "weak_consensus"
    assert calls == []
