"""Static policy contracts for the disabled Hermes pilot examples."""

from __future__ import annotations

from pathlib import Path

import yaml

_DEPLOY = Path(__file__).parents[1] / "deploy" / "hermes-supervisor"


def test_hermes_config_is_disabled_and_exposes_only_fixed_read_tool():
    config = yaml.safe_load((_DEPLOY / "config.yaml.example").read_text(encoding="utf-8"))

    assert config["toolsets"] == ["mcp-tai"]
    assert set(config["mcp_servers"]) == {"tai"}
    server = config["mcp_servers"]["tai"]
    assert server["enabled"] is False
    assert server["trust"] == "untrusted"
    assert server["tools"] == {
        "include": ["get_tai_status"],
        "resources": False,
        "prompts": False,
    }
    assert server["env"] == {}
    assert server["command"] == "/opt/hermes/.venv/bin/python"
    assert server["args"][0] == "/opt/tai-supervisor/mcp_server.py"
    assert server["args"][-2:] == ["--snapshot", "/run/tai/snapshot.json"]
    assert "gateway" not in config
    assert "cron" not in config
    assert "platforms" not in config


def test_compose_example_uses_full_process_isolation_and_no_default_network():
    compose = yaml.safe_load((_DEPLOY / "compose.yaml.example").read_text(encoding="utf-8"))
    service = compose["services"]["hermes-supervisor"]

    assert service["profiles"] == ["pilot"]
    assert service["network_mode"] == "none"
    assert service["read_only"] is True
    assert service["cap_drop"] == ["ALL"]
    assert "no-new-privileges:true" in service["security_opt"]
    assert not service.get("ports")
    assert service["user"] != "0:0"
    assert "HERMES_UID" in service["user"]
    assert "HERMES_GID" in service["user"]
    assert service["environment"] == {
        "HOME": "/var/lib/hermes",
        "HERMES_HOME": "/var/lib/hermes",
    }
    assert "@sha256:" in service["image"] or "HERMES_SUPERVISOR_IMAGE" in service["image"]
    assert any(
        volume.get("target") == "/run/tai/snapshot.json" and volume.get("read_only") is True
        for volume in service["volumes"]
        if isinstance(volume, dict)
    )
    assert any(
        volume.get("target") == "/var/lib/hermes"
        and "HERMES_SUPERVISOR_HOME" in volume.get("source", "")
        for volume in service["volumes"]
        if isinstance(volume, dict)
    )
    assert any(
        volume.get("target") == "/run/supervisor"
        and "HERMES_SUPERVISOR_RUN_DIR" in volume.get("source", "")
        for volume in service["volumes"]
        if isinstance(volume, dict)
    )
    assert "/run/supervisor/usage.json" in service["command"]
    assert not any(
        "state.db" in str(volume) or "TradingAgents" in str(volume) for volume in service["volumes"]
    )


def test_audited_image_bundles_only_standalone_read_adapter():
    dockerfile = (_DEPLOY / "Dockerfile").read_text(encoding="utf-8")

    assert "ARG HERMES_BASE_IMAGE" in dockerfile
    assert "@sha256:" in dockerfile
    assert "/opt/hermes/.venv/bin/python -c 'from mcp.server.fastmcp import FastMCP'" in dockerfile
    assert (
        "COPY --chown=0:0 --chmod=0444 tradingagents/supervisor/mcp_server.py "
        "/opt/tai-supervisor/mcp_server.py"
    ) in dockerfile
    assert "COPY . ." not in dockerfile


def test_runtime_policy_and_systemd_timer_are_inert_and_timezone_explicit():
    policy = yaml.safe_load((_DEPLOY / "policy.yaml.example").read_text(encoding="utf-8"))
    service = (_DEPLOY / "systemd" / "tai-hermes-review.service.example").read_text(
        encoding="utf-8"
    )
    timer = (_DEPLOY / "systemd" / "tai-hermes-review.timer.example").read_text(encoding="utf-8")

    assert policy["task"]["enabled"] is False
    assert policy["budget"]["provider_hard_cap_confirmed"] is False
    assert "ExecStart=" in service and "exec supervisor run" in service
    assert "WorkingDirectory=/" in service
    assert "tradingagents exec supervisor run" in service
    assert "OnCalendar=*-*-* 09:00:00 Europe/Madrid" in timer
    assert "Persistent=true" in timer
