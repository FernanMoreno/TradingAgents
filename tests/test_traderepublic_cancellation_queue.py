from datetime import datetime, timedelta, timezone

from typer.testing import CliRunner

from cli.exec_commands import exec_app
from tradingagents.execution.broker.traderepublic.service import TradeRepublicService
from tradingagents.execution.models import CancellationRequest, OrderSide
from tradingagents.execution.store import ExecutionStore


def _request():
    now = datetime.now(timezone.utc)
    return CancellationRequest(
        request_id="cancel-queue-test",
        account_key="opaque-account-key",
        mode="live",
        order_id="order-live-1",
        instrument_isin="DE0007164600",
        exchange_id="LSX",
        side=OrderSide.BUY,
        quantity=2,
        filled_quantity=1,
        order_type="limit",
        status_before="partially_filled",
        requested_at=now,
        expires_at=now + timedelta(minutes=10),
        nonce="a" * 32,
    )


def test_cli_owner_approval_dispatches_exact_cancel_once(tmp_path, monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_EXEC_HOME", str(tmp_path))
    store = ExecutionStore(tmp_path / "state.db")
    store.create_cancellation_request(_request())
    calls = []
    monkeypatch.setattr(
        TradeRepublicService,
        "dispatch_cancel_request",
        lambda self, request_id: calls.append(request_id) or {
            "request_id": request_id, "state": "canceled", "replacement_allowed": True,
        },
    )

    result = CliRunner().invoke(exec_app, ["queue", "cancel-approve", "cancel-queue-test"])

    assert result.exit_code == 0, result.output
    assert calls == ["cancel-queue-test"]
    assert store.get_cancellation_request("cancel-queue-test")["state"] == "approved"


def test_cli_reject_keeps_live_order_blocked_and_listing_hides_internal_keys(
    tmp_path, monkeypatch,
):
    monkeypatch.setenv("TRADINGAGENTS_EXEC_HOME", str(tmp_path))
    store = ExecutionStore(tmp_path / "state.db")
    store.create_cancellation_request(_request())

    runner = CliRunner()
    listing = runner.invoke(exec_app, ["queue", "cancellations"])
    assert listing.exit_code == 0, listing.output
    assert "cancel-queue-test" in listing.output
    assert "opaque-account-key" not in listing.output
    assert "nonce" not in listing.output

    rejected = runner.invoke(exec_app, ["queue", "cancel-reject", "cancel-queue-test"])
    assert rejected.exit_code == 0, rejected.output
    active = store.active_cancellation_for_instrument(
        "DE0007164600", "opaque-account-key", "live",
    )
    assert active is not None
    assert active["state"] == "denied"
