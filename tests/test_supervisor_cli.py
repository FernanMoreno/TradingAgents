"""CLI contract for explicit offline supervisor snapshots."""

from __future__ import annotations

import json

import yaml
from typer.testing import CliRunner

from cli.exec_commands import exec_app


def _policy(tmp_path, *, enabled=False, hard_cap=False, mode="paper"):
    return {
        "mode": mode,
        "execution_db": str(tmp_path / "execution.db"),
        "snapshot_path": str(tmp_path / "snapshot.json"),
        "project_root": None,
        "supervisor_db": str(tmp_path / "supervisor.db"),
        "compose_file": str(tmp_path / "compose.yaml"),
        "hermes_config": str(tmp_path / "profile" / "config.yaml"),
        "profile_home": str(tmp_path / "profile"),
        "run_root": str(tmp_path / "runs"),
        "image": "example.invalid/hermes@sha256:" + "a" * 64,
        "task": {
            "task_id": "daily-review",
            "local_time": "09:00",
            "timezone": "Europe/Madrid",
            "enabled": enabled,
            "max_attempts": 2,
            "max_duration_seconds": 60,
            "misfire_grace_seconds": 300,
            "destination_ref": "local_summary",
        },
        "local_destinations": {"local_summary": str(tmp_path / "reports")},
        "budget": {
            "provider": "test-provider",
            "model": "test-model",
            "max_calls_per_day": 6,
            "max_task_calls": 3,
            "daily_cost_limit_usd": 0.2,
            "max_task_cost_usd": 0.05,
            "max_task_duration_seconds": 60,
            "provider_hard_cap_confirmed": hard_cap,
        },
    }


def _write_policy(path, values):
    path.write_text(yaml.safe_dump(values), encoding="utf-8")
    path.chmod(0o600)


def test_snapshot_command_missing_database_emits_unknown_json_without_creating_it(tmp_path):
    database = tmp_path / "missing.db"
    result = CliRunner().invoke(
        exec_app,
        ["supervisor", "snapshot", "--db", str(database), "--mode", "paper"],
    )

    assert result.exit_code == 0
    snapshot = json.loads(result.stdout)
    assert snapshot["mode"] == "paper"
    assert snapshot["audit_integrity"] == "unknown"
    assert "execution_store_unavailable" in snapshot["warnings"]
    assert not database.exists()


def test_run_command_with_disabled_task_does_not_create_supervisor_state(tmp_path):
    path = tmp_path / "policy.yaml"
    _write_policy(path, _policy(tmp_path))

    result = CliRunner().invoke(
        exec_app,
        ["supervisor", "run", "--config", str(path), "--task", "daily-review"],
    )

    assert result.exit_code == 0
    assert json.loads(result.stdout)["status"] == "disabled"
    assert not (tmp_path / "supervisor.db").exists()


def test_enabled_run_refuses_before_store_or_process_without_provider_hard_cap(tmp_path):
    path = tmp_path / "policy.yaml"
    _write_policy(path, _policy(tmp_path, enabled=True, hard_cap=False))

    result = CliRunner().invoke(
        exec_app,
        ["supervisor", "run", "--config", str(path), "--task", "daily-review"],
    )

    assert result.exit_code == 3
    assert json.loads(result.stdout)["status"] == "provider_hard_cap_required"
    assert not (tmp_path / "supervisor.db").exists()


def test_live_mode_is_refused_before_store_or_database_access(tmp_path):
    path = tmp_path / "policy.yaml"
    _write_policy(path, _policy(tmp_path, enabled=True, hard_cap=True, mode="live"))

    result = CliRunner().invoke(
        exec_app,
        ["supervisor", "run", "--config", str(path), "--task", "daily-review"],
    )

    assert result.exit_code == 3
    assert json.loads(result.stdout)["status"] == "paper_mode_required"
    assert not (tmp_path / "supervisor.db").exists()
