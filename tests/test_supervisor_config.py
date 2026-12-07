"""Runtime config rejects ambient credentials and policy extensions."""

from __future__ import annotations

import pytest
import yaml

from tradingagents.supervisor.config import load_runtime_config


def _config():
    return {
        "mode": "paper",
        "execution_db": "/tmp/tai/state.db",
        "snapshot_path": "/tmp/tai/snapshot.json",
        "project_root": None,
        "supervisor_db": "/tmp/supervisor/state.db",
        "compose_file": "/tmp/deploy/compose.yaml",
        "hermes_config": "/tmp/hermes-profile/config.yaml",
        "profile_home": "/tmp/hermes-profile",
        "run_root": "/tmp/supervisor/runs",
        "image": "example.invalid/hermes@sha256:" + "a" * 64,
        "task": {
            "task_id": "daily-review",
            "local_time": "09:00",
            "timezone": "Europe/Madrid",
            "enabled": False,
            "max_attempts": 2,
            "max_duration_seconds": 60,
            "misfire_grace_seconds": 300,
            "destination_ref": "local_summary",
        },
        "local_destinations": {"local_summary": "/tmp/tai/reports"},
        "budget": {
            "provider": "test-provider",
            "model": "test-model",
            "max_calls_per_day": 6,
            "max_task_calls": 3,
            "daily_cost_limit_usd": 0.2,
            "max_task_cost_usd": 0.05,
            "max_task_duration_seconds": 60,
            "provider_hard_cap_confirmed": False,
        },
    }


def _write_config(path, values):
    path.write_text(yaml.safe_dump(values), encoding="utf-8")
    path.chmod(0o600)


def test_runtime_config_is_explicit_and_allows_safe_disabled_defaults(tmp_path):
    path = tmp_path / "policy.yaml"
    _write_config(path, _config())

    loaded = load_runtime_config(path)

    assert loaded.mode == "paper"
    assert loaded.task.enabled is False
    assert loaded.budget.provider_hard_cap_confirmed is False


def test_runtime_config_rejects_provider_secrets_and_unknown_policy_fields(tmp_path):
    path = tmp_path / "policy.yaml"
    values = _config()
    values["OPENAI_API_KEY"] = "secret"
    _write_config(path, values)

    with pytest.raises(ValueError, match="supervisor_config_invalid"):
        load_runtime_config(path)

    values = _config()
    values["budget"]["OPENAI_API_KEY"] = "secret"
    _write_config(path, values)
    with pytest.raises(ValueError, match="supervisor_config_invalid"):
        load_runtime_config(path)


def test_runtime_config_requires_private_regular_file(tmp_path):
    path = tmp_path / "policy.yaml"
    _write_config(path, _config())
    path.chmod(0o644)
    with pytest.raises(ValueError, match="supervisor_config_not_private"):
        load_runtime_config(path)

    path.chmod(0o600)
    link = tmp_path / "policy-link.yaml"
    link.symlink_to(path)
    with pytest.raises(ValueError, match="supervisor_config_invalid"):
        load_runtime_config(link)


def test_task_and_budget_duration_must_match(tmp_path):
    values = _config()
    values["task"]["max_duration_seconds"] = 120
    path = tmp_path / "policy.yaml"
    _write_config(path, values)

    with pytest.raises(ValueError, match="supervisor_config_invalid"):
        load_runtime_config(path)
