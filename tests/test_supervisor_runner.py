"""Bounded one-shot runner contracts; subprocess calls are replaced in tests."""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest
import yaml

from tradingagents.execution.audit import AuditLog
from tradingagents.execution.store import ExecutionStore
from tradingagents.supervisor.budget import BudgetPolicy
from tradingagents.supervisor.runner import (
    HermesRunner,
    ProcessOutcome,
    RunnerConfig,
    RunnerConfigurationError,
)
from tradingagents.supervisor.snapshot import build_snapshot
from tradingagents.supervisor.store import BudgetAdmissionError, SupervisorStore

_DEPLOY = Path(__file__).parents[1] / "deploy" / "hermes-supervisor"
_USAGE = Path(__file__).parent / "fixtures" / "supervisor_usage" / "complete.json"


def _policy(**overrides):
    values = {
        "provider": "test-provider",
        "model": "test-model",
        "max_calls_per_day": 6,
        "max_task_calls": 3,
        "daily_cost_limit_usd": 0.20,
        "max_task_cost_usd": 0.05,
        "max_task_duration_seconds": 60,
        "provider_hard_cap_confirmed": True,
    }
    values.update(overrides)
    return BudgetPolicy.model_validate(values)


def _runner(tmp_path):
    now = datetime.now(timezone.utc)
    database = tmp_path / "state.db"
    store = ExecutionStore(database)
    AuditLog(store).append("synthetic_event", {})
    store.record_watch_pass("account-key", "paper", now.date().isoformat(), now.timestamp(), 1.0)
    snapshot_path = tmp_path / "snapshot.json"
    snapshot_path.write_text(
        build_snapshot(
            database,
            mode="paper",
            now=now,
            max_age_seconds=60,
        ).model_dump_json(),
        encoding="utf-8",
    )

    config = yaml.safe_load((_DEPLOY / "config.yaml.example").read_text(encoding="utf-8"))
    config["mcp_servers"]["tai"]["enabled"] = True
    profile = tmp_path / "isolated-profile"
    run_root = tmp_path / "runs"
    profile.mkdir(mode=0o700)
    run_root.mkdir(mode=0o700)
    config_path = profile / "config.yaml"
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    config_path.chmod(0o600)

    supervisor_store = SupervisorStore(tmp_path / "supervisor.db")
    runner = HermesRunner(
        supervisor_store,
        RunnerConfig(
            compose_file=_DEPLOY / "compose.yaml.example",
            snapshot_path=snapshot_path,
            hermes_config=config_path,
            profile_home=profile,
            run_root=run_root,
            image="example.invalid/hermes@sha256:" + "a" * 64,
            mode="paper",
        ),
    )
    return runner, supervisor_store, profile, run_root


def test_runner_uses_allowlisted_environment_and_complete_usage(monkeypatch, tmp_path):
    runner, store, _, run_root = _runner(tmp_path)
    monkeypatch.setenv("TRADINGAGENTS_TR_PHONE", "+491234567890")
    monkeypatch.setenv("TRADINGAGENTS_TR_SESSION_FILE", "/tmp/private-session.json")
    monkeypatch.setenv("TRADINGAGENTS_TR_PIN", "TAI_PIN_SENTINEL")
    monkeypatch.setenv("TRADINGAGENTS_EXEC_MODE", "live")
    monkeypatch.setenv("OPENAI_API_KEY", "HERMES_PROVIDER_SECRET_SENTINEL")

    def fake_run(command, *, env, cwd, timeout, on_started):
        assert command[:2] == ["docker", "compose"]
        assert "--pull" in command and "never" in command
        assert "--profile" in command and "pilot" in command
        assert command[-1] == "hermes-supervisor"
        assert timeout == 60
        assert "TRADINGAGENTS_TR_PHONE" not in env
        assert "TRADINGAGENTS_TR_SESSION_FILE" not in env
        assert "TRADINGAGENTS_TR_PIN" not in env
        assert "TRADINGAGENTS_EXEC_MODE" not in env
        assert "OPENAI_API_KEY" not in env
        on_started()
        usage_path = Path(env["HERMES_SUPERVISOR_RUN_DIR"]) / "usage.json"
        usage_path.write_text(_USAGE.read_text(encoding="utf-8"), encoding="utf-8")
        return ProcessOutcome(returncode=0, stdout="safe local report", timed_out=False)

    monkeypatch.setattr(runner, "_run_compose", fake_run)

    result = runner.run_once("scheduled-review", _policy())

    assert result.status == "completed"
    assert result.output == "safe local report"
    assert store.summary()["calls_spent"] == 3
    assert store.summary()["accounting_status"] == "known"
    assert list(run_root.iterdir()) == []


def test_disabled_or_overbroad_hermes_config_refuses_before_reserving(tmp_path):
    runner, store, _, _ = _runner(tmp_path)
    config = yaml.safe_load(runner.config.hermes_config.read_text(encoding="utf-8"))
    config["mcp_servers"]["tai"]["enabled"] = False
    runner.config.hermes_config.write_text(yaml.safe_dump(config), encoding="utf-8")

    with pytest.raises(RunnerConfigurationError, match="mcp_policy_invalid"):
        runner.run_once("scheduled-review", _policy())

    assert store.summary()["calls_reserved"] == 0


def test_stale_or_unverified_snapshot_refuses_before_reserving(tmp_path):
    runner, store, _, _ = _runner(tmp_path)
    snapshot = json.loads(runner.config.snapshot_path.read_text(encoding="utf-8"))
    snapshot["sources"][0]["freshness"] = "stale"
    runner.config.snapshot_path.write_text(json.dumps(snapshot), encoding="utf-8")

    with pytest.raises(RunnerConfigurationError, match="snapshot_not_current"):
        runner.run_once("scheduled-review", _policy())

    assert store.summary()["calls_reserved"] == 0


def test_missing_usage_or_timeout_marks_accounting_unknown(monkeypatch, tmp_path):
    runner, store, _, run_root = _runner(tmp_path)

    def fake_timeout(command, *, env, cwd, timeout, on_started):
        on_started()
        return ProcessOutcome(returncode=-15, stdout="", timed_out=True)

    monkeypatch.setattr(runner, "_run_compose", fake_timeout)

    result = runner.run_once("scheduled-review", _policy())

    assert result.status == "unknown"
    assert result.timed_out is True
    assert store.summary()["accounting_status"] == "unknown"
    assert list(run_root.iterdir()) == []
    with pytest.raises(BudgetAdmissionError, match="usage_accounting_unknown"):
        store.reserve("next-review", _policy())


def test_invalid_digest_is_rejected_before_reserving(tmp_path):
    runner, store, _, _ = _runner(tmp_path)
    object.__setattr__(runner.config, "image", "latest")

    with pytest.raises(RunnerConfigurationError, match="image_digest_required"):
        runner.run_once("scheduled-review", _policy())

    assert store.summary()["calls_reserved"] == 0


def test_live_mode_is_rejected_before_reserving(tmp_path):
    runner, store, _, _ = _runner(tmp_path)
    object.__setattr__(runner.config, "mode", "live")

    with pytest.raises(RunnerConfigurationError, match="paper_mode_required"):
        runner.run_once("scheduled-review", _policy())

    assert store.summary()["calls_reserved"] == 0


def test_secret_in_hermes_config_is_rejected_before_reserving(tmp_path):
    runner, store, _, _ = _runner(tmp_path)
    config = yaml.safe_load(runner.config.hermes_config.read_text(encoding="utf-8"))
    config["mcp_servers"]["tai"]["env"] = {"OPENAI_API_KEY": "provider-secret"}
    runner.config.hermes_config.write_text(yaml.safe_dump(config), encoding="utf-8")

    with pytest.raises(RunnerConfigurationError, match="mcp_policy_invalid"):
        runner.run_once("scheduled-review", _policy())

    assert store.summary()["calls_reserved"] == 0


def test_compose_policy_change_is_rejected_before_reserving(tmp_path):
    runner, store, _, _ = _runner(tmp_path)
    compose = yaml.safe_load(runner.config.compose_file.read_text(encoding="utf-8"))
    compose["services"]["hermes-supervisor"]["privileged"] = True
    compose_path = tmp_path / "unsafe-compose.yaml"
    compose_path.write_text(yaml.safe_dump(compose), encoding="utf-8")
    object.__setattr__(runner.config, "compose_file", compose_path)

    with pytest.raises(RunnerConfigurationError, match="compose_policy_invalid"):
        runner.run_once("scheduled-review", _policy())

    assert store.summary()["calls_reserved"] == 0


def test_compose_unavailable_releases_reservation_and_cleans_run_dir(monkeypatch, tmp_path):
    runner, store, _, run_root = _runner(tmp_path)

    def unavailable(*args, **kwargs):
        raise FileNotFoundError("docker not found")

    monkeypatch.setattr(runner, "_run_compose", unavailable)

    result = runner.run_once("scheduled-review", _policy())

    assert result.status == "not_started"
    assert store.summary()["calls_reserved"] == 0
    assert store.summary()["accounting_status"] == "known"
    assert list(run_root.iterdir()) == []


def test_process_timeout_terminates_child_group_and_removes_compose_project(monkeypatch, tmp_path):
    runner, _, _, _ = _runner(tmp_path)
    cleaned = []
    monkeypatch.setattr(
        "tradingagents.supervisor.runner.subprocess.run",
        lambda command, **kwargs: cleaned.append(command),
    )
    started = []

    outcome = runner._run_compose(
        [
            sys.executable,
            "-c",
            "import time; print('child-started', flush=True); time.sleep(10)",
            "run",
        ],
        env={"PATH": os.environ.get("PATH", "/usr/bin:/bin")},
        cwd=tmp_path,
        timeout=0.1,
        on_started=lambda: started.append(True),
    )

    assert started == [True]
    assert outcome.timed_out is True
    assert outcome.returncode is not None and outcome.returncode < 0
    assert "child-started" in outcome.stdout
    assert len(cleaned) == 1
    assert cleaned[0][-3:] == ["--remove-orphans", "--timeout", "1"]
