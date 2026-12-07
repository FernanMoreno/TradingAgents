from typer.testing import CliRunner

from cli.traderepublic_commands import tr_app


def test_trade_republic_cli_lists_the_agent_workflows():
    result = CliRunner().invoke(tr_app, ["--help"])

    assert result.exit_code == 0
    assert "account" in result.stdout
    assert "watchlists" in result.stdout
    assert "analyze" in result.stdout
    assert "order" in result.stdout


def test_order_request_cli_only_stages_for_approval(monkeypatch):
    calls = []

    class Service:
        def request_order(self, **kwargs):
            calls.append(kwargs)
            return {"state": "pending_approval", "intent_id": "intent-test"}

    monkeypatch.setattr("cli.traderepublic_commands.service_factory", lambda: Service())
    result = CliRunner().invoke(
        tr_app,
        [
            "order", "request", "--isin", "DE0007164600", "--exchange-id", "LSX",
            "--side", "buy", "--quantity", "2", "--order-type", "limit",
            "--limit-price", "100",
        ],
    )

    assert result.exit_code == 0, result.stdout
    assert calls == [{
        "isin": "DE0007164600", "exchange_id": "LSX", "side": "buy", "quantity": 2,
        "order_type": "limit", "limit_price": 100.0,
    }]
    assert "pending_approval" in result.stdout
    assert "intent-test" in result.stdout


def test_order_cancel_cli_uses_audited_reconciliation_service(monkeypatch):
    calls = []

    class Service:
        def cancel_order(self, order_id):
            calls.append(order_id)
            return {"order_id": order_id, "state": "canceled", "confirmed": True}

    monkeypatch.setattr("cli.traderepublic_commands.service_factory", lambda: Service())
    result = CliRunner().invoke(
        tr_app, ["order", "cancel", "550e8400-e29b-41d4-a716-446655440000", "--yes"]
    )

    assert result.exit_code == 0, result.stdout
    assert calls == ["550e8400-e29b-41d4-a716-446655440000"]
    assert '"confirmed": true' in result.stdout
