"""Strict, credential-free configuration for a local supervisor task."""

from __future__ import annotations

import stat
from dataclasses import dataclass
from pathlib import Path

import yaml

from tradingagents.supervisor.budget import BudgetPolicy
from tradingagents.supervisor.schedule import ScheduledTask

_TOP_LEVEL = {
    "mode",
    "execution_db",
    "snapshot_path",
    "project_root",
    "supervisor_db",
    "compose_file",
    "hermes_config",
    "profile_home",
    "run_root",
    "image",
    "task",
    "budget",
    "local_destinations",
}
_TASK_FIELDS = {
    "task_id",
    "local_time",
    "timezone",
    "enabled",
    "max_attempts",
    "max_duration_seconds",
    "misfire_grace_seconds",
    "destination_ref",
}


@dataclass(frozen=True)
class SupervisorRuntimeConfig:
    mode: str
    execution_db: Path
    snapshot_path: Path
    project_root: Path | None
    supervisor_db: Path
    compose_file: Path
    hermes_config: Path
    profile_home: Path
    run_root: Path
    image: str
    task: ScheduledTask
    budget: BudgetPolicy
    local_destinations: dict[str, Path]


def _path_value(value: object, *, optional: bool = False) -> Path | None:
    if optional and value is None:
        return None
    if not isinstance(value, str) or not value or "\x00" in value:
        raise ValueError("supervisor_config_invalid")
    path = Path(value).expanduser()
    if not path.is_absolute():
        raise ValueError("supervisor_config_invalid")
    return path


def load_runtime_config(path: str | Path) -> SupervisorRuntimeConfig:
    """Load a private, bounded YAML file with no credential or extension fields."""
    config_path = Path(path).expanduser()
    try:
        if config_path.is_symlink():
            raise ValueError("supervisor_config_invalid")
        resolved = config_path.resolve(strict=True)
        metadata = resolved.stat()
        if (
            not stat.S_ISREG(metadata.st_mode)
            or metadata.st_mode & 0o077
            or metadata.st_size > 64_000
        ):
            raise ValueError("supervisor_config_not_private")
        content = resolved.read_text(encoding="utf-8")
        raw = yaml.safe_load(content)
    except ValueError:
        raise
    except (OSError, RuntimeError, UnicodeError, yaml.YAMLError):
        raise ValueError("supervisor_config_invalid") from None
    if not isinstance(raw, dict) or set(raw) != _TOP_LEVEL:
        raise ValueError("supervisor_config_invalid")
    if raw.get("mode") not in {"paper", "live"}:
        raise ValueError("supervisor_config_invalid")
    task_values = raw.get("task")
    if not isinstance(task_values, dict) or set(task_values) != _TASK_FIELDS:
        raise ValueError("supervisor_config_invalid")
    image = raw.get("image")
    if not isinstance(image, str) or not image:
        raise ValueError("supervisor_config_invalid")
    budget_values = raw.get("budget")
    if not isinstance(budget_values, dict):
        raise ValueError("supervisor_config_invalid")
    destination_values = raw.get("local_destinations")
    if not isinstance(destination_values, dict):
        raise ValueError("supervisor_config_invalid")
    try:
        budget = BudgetPolicy.model_validate(budget_values)
        task = ScheduledTask(**task_values)
    except (TypeError, ValueError):
        raise ValueError("supervisor_config_invalid") from None
    if task.max_duration_seconds != budget.max_task_duration_seconds:
        raise ValueError("supervisor_config_invalid")

    required_paths = {
        key: _path_value(raw.get(key))
        for key in (
            "execution_db",
            "snapshot_path",
            "supervisor_db",
            "compose_file",
            "hermes_config",
            "profile_home",
            "run_root",
        )
    }
    project_root = _path_value(raw.get("project_root"), optional=True)
    destinations: dict[str, Path] = {}
    for name, value in destination_values.items():
        if (
            not isinstance(name, str)
            or not name
            or any(
                ch not in "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-"
                for ch in name
            )
        ):
            raise ValueError("supervisor_config_invalid")
        destination_path = _path_value(value)
        assert destination_path is not None
        destinations[name] = destination_path
    assert all(value is not None for value in required_paths.values())
    return SupervisorRuntimeConfig(
        mode=raw["mode"],
        execution_db=required_paths["execution_db"],
        snapshot_path=required_paths["snapshot_path"],
        project_root=project_root,
        supervisor_db=required_paths["supervisor_db"],
        compose_file=required_paths["compose_file"],
        hermes_config=required_paths["hermes_config"],
        profile_home=required_paths["profile_home"],
        run_root=required_paths["run_root"],
        image=image,
        task=task,
        budget=budget,
        local_destinations=destinations,
    )
