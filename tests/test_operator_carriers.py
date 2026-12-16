import json
import os
import time
from datetime import datetime, timedelta, timezone

import pytest

from tradingagents.evaluation.operator_carriers import (
    OperatorCarrierError,
    ScheduledOperatorCarrier,
)
from tradingagents.execution.mandate import AgentMandate


def _mandate():
    now = datetime.now(timezone.utc)
    return AgentMandate.model_validate({
        "mandate_id": "mandate-carrier-test", "environment": "live",
        "account_scope": "account-carrier-test",
        "universe": [{"isin": "DE0007164600", "exchange_id": "LSX", "currency": "EUR"}],
        "tier": "stage", "max_orders_per_session": 2, "max_notional_per_session": 500,
        "valid_from": now - timedelta(minutes=1), "valid_until": now + timedelta(hours=1),
        "max_wait_seconds": 20, "max_session_minutes": 5,
    })


@pytest.mark.parametrize("client", ["claude", "codex", "opencode"])
def test_scheduled_carriers_keep_client_env_clean_and_bind_live_server(
    tmp_path, monkeypatch, client,
):
    capture = tmp_path / f"{client}.json"
    if client == "claude":
        events = [{"type": "result", "result": "done", "subtype": "success"}]
    elif client == "codex":
        events = [
            {"type": "item.completed", "item": {"type": "agent_message", "text": "done"}},
            {"type": "turn.completed", "usage": {"input_tokens": 1}},
        ]
    else:
        events = [{"type": "text", "part": {"text": "done"}}]
    script = tmp_path / f"fake-{client}"
    payload = "\n".join(json.dumps(event) for event in events)
    config_read = (
        "if '--mcp-config' in sys.argv:\n"
        "  config = json.load(open(sys.argv[sys.argv.index('--mcp-config') + 1], encoding='utf-8'))\n"
        "elif any(arg.startswith('mcp_servers.') for arg in sys.argv):\n"
        "  config = next(arg for arg in sys.argv if arg.startswith('mcp_servers.'))\n"
        "else:\n"
        "  config = json.load(open(os.path.join(os.getcwd(), 'opencode.json'), encoding='utf-8'))\n"
    )
    script.write_text(
        "#!/usr/bin/env python3\n"
        "import json, os, sys\n"
        f"{config_read}"
        f"open({str(capture)!r}, 'w').write(json.dumps({{'argv': sys.argv[1:], 'env': dict(os.environ), 'config': config}}))\n"
        f"print({payload!r}, end='\\n')\n",
        encoding="utf-8",
    )
    script.chmod(0o700)
    monkeypatch.setenv("PATH", f"{tmp_path}:{os.environ['PATH']}")
    monkeypatch.setenv("TRADINGAGENTS_TR_SESSION_TOKEN", "must-not-reach-client")
    monkeypatch.setenv("OPENAI_API_KEY", "client-api-key-must-not-be-inherited")
    lease = {
        "scope_id": "mandate:opaque", "lease_id": "lease-private-id",
        "token": "lease-private-token", "fencing_token": 2,
    }
    consumed = []
    result = ScheduledOperatorCarrier(
        client, executable=script.name, timeout_seconds=2,
    ).run(
        "Review account.", mandate=_mandate(), lease=lease,
        lease_check=lambda: True, deadline_monotonic=time.monotonic() + 5,
        consume_provider_quota=lambda *args: consumed.append(args),
        model="provider/model", effort="high",
    )

    launched = json.loads(capture.read_text(encoding="utf-8"))
    assert result["iterations"] == 1
    assert consumed == [("provider", 1, 120)]
    assert "TRADINGAGENTS_TR_SESSION_TOKEN" not in launched["env"]
    assert "OPENAI_API_KEY" not in launched["env"]
    assert set(launched["env"]) <= {"HOME", "PATH", "LANG"}
    assert "must-not-reach-client" not in json.dumps(launched)
    assert "client-api-key-must-not-be-inherited" not in json.dumps(launched)

    if client == "claude":
        server = launched["config"]["mcpServers"]["tradingagents-traderepublic"]
        server_env = server["env"]
    elif client == "codex":
        setting = launched["config"]
        assert "tradingagents-traderepublic" in setting
        assert "TRADINGAGENTS_OPERATOR_SCHEDULED" in setting
        assert "lease-private-token" in setting
        assert "must-not-reach-client" not in setting
        return
    else:
        server_env = launched["config"]["mcp"]["servers"]["tradingagents-traderepublic"]["environment"]

    assert server_env["TRADINGAGENTS_MCP_TIER"] == "stage"
    assert server_env["TRADINGAGENTS_OPERATOR_SCHEDULED"] == "1"
    assert server_env["TRADINGAGENTS_OPERATOR_LEASE_TOKEN"] == "lease-private-token"


def test_scheduled_carrier_refuses_to_launch_after_lease_loss(tmp_path):
    carrier = ScheduledOperatorCarrier("codex", executable="missing-codex")

    with pytest.raises(OperatorCarrierError, match="lease"):
        carrier.run(
            "Review account.", mandate=_mandate(), lease={}, lease_check=lambda: False,
            deadline_monotonic=time.monotonic() + 5,
            consume_provider_quota=lambda *_args: None,
            model="provider/model",
        )
