"""Isolated, bounded, one-shot Hermes process runner."""

from __future__ import annotations

import os
import re
import shutil
import signal
import stat
import subprocess
import tempfile
import threading
import time
from collections.abc import Callable
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

import yaml

from tradingagents.supervisor.budget import (
    BudgetPolicy,
    UsageReport,
    UsageReportError,
    read_usage_file,
)
from tradingagents.supervisor.models import SupervisorSnapshot
from tradingagents.supervisor.store import SupervisorStore

_IMAGE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/-]*@sha256:[0-9a-f]{64}$")
_MAX_SNAPSHOT_BYTES = 128_000
_MAX_OUTPUT_BYTES = 32_768
_DOCKER_ENV = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "DOCKER_HOST",
    "DOCKER_CONTEXT",
    "DOCKER_CONFIG",
    "DOCKER_TLS_VERIFY",
    "DOCKER_CERT_PATH",
)


class RunnerConfigurationError(ValueError):
    """The reviewed local deployment policy is absent or has drifted."""


class RunnerExecutionError(RuntimeError):
    """A local runner failure occurred; the message is a fixed code."""


@dataclass(frozen=True)
class RunnerConfig:
    compose_file: Path
    snapshot_path: Path
    hermes_config: Path
    profile_home: Path
    run_root: Path
    image: str
    mode: Literal["paper", "live"]


@dataclass(frozen=True)
class ProcessOutcome:
    returncode: int | None
    stdout: str
    timed_out: bool


@dataclass(frozen=True)
class RunResult:
    run_id: str
    status: str
    output: str
    returncode: int | None
    timed_out: bool
    usage: UsageReport | None


@dataclass(frozen=True)
class _Prepared:
    compose_file: Path
    snapshot_path: Path
    hermes_config: Path
    profile_home: Path
    run_root: Path
    snapshot: SupervisorSnapshot


def _configuration_error(code: str) -> RunnerConfigurationError:
    return RunnerConfigurationError(code)


def _regular_file(path: Path, *, code: str, max_bytes: int | None = None) -> Path:
    expanded = path.expanduser()
    try:
        if expanded.is_symlink():
            raise _configuration_error(code)
        resolved = expanded.resolve(strict=True)
        metadata = resolved.stat()
    except RunnerConfigurationError:
        raise
    except (OSError, RuntimeError, ValueError):
        raise _configuration_error(code) from None
    if not stat.S_ISREG(metadata.st_mode) or (
        max_bytes is not None and metadata.st_size > max_bytes
    ):
        raise _configuration_error(code)
    return resolved


def _private_directory(path: Path, *, code: str) -> Path:
    expanded = path.expanduser()
    try:
        if expanded.is_symlink():
            raise _configuration_error(code)
        resolved = expanded.resolve(strict=True)
        metadata = resolved.stat()
    except RunnerConfigurationError:
        raise
    except (OSError, RuntimeError, ValueError):
        raise _configuration_error(code) from None
    if not stat.S_ISDIR(metadata.st_mode) or metadata.st_mode & 0o077:
        raise _configuration_error(code)
    return resolved


def _load_yaml(path: Path, *, code: str):
    try:
        return yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, yaml.YAMLError):
        raise _configuration_error(code) from None


def _expected_hermes_config() -> dict:
    return {
        "toolsets": ["mcp-tai"],
        "agent": {"max_turns": 2},
        "mcp_servers": {
            "tai": {
                "command": "/opt/hermes/.venv/bin/python",
                "args": [
                    "/opt/tai-supervisor/mcp_server.py",
                    "--snapshot",
                    "/run/tai/snapshot.json",
                ],
                "env": {},
                "enabled": True,
                "timeout": 10,
                "connect_timeout": 5,
                "supports_parallel_tool_calls": False,
                "trust": "untrusted",
                "tools": {
                    "include": ["get_tai_status"],
                    "resources": False,
                    "prompts": False,
                },
            }
        },
    }


def _expected_compose() -> dict:
    return {
        "image": "${HERMES_SUPERVISOR_IMAGE:?set an audited Hermes image by immutable digest}",
        "profiles": ["pilot"],
        "entrypoint": ["hermes"],
        "command": [
            "chat",
            "--oneshot",
            "-q",
            "Report the current TAI status from the read-only MCP tool. Label missing or stale facts as unknown.",
            "--provider",
            "${HERMES_PROVIDER:?choose the provider after the pilot gate}",
            "--model",
            "${HERMES_MODEL:?choose the model after the pilot gate}",
            "--toolsets",
            "mcp-tai",
            "--max-turns",
            "2",
            "--usage-file",
            "/run/supervisor/usage.json",
        ],
        "network_mode": "none",
        "read_only": True,
        "user": "${HERMES_UID:?set the unprivileged host uid}:${HERMES_GID:?set the unprivileged host gid}",
        "cap_drop": ["ALL"],
        "security_opt": ["no-new-privileges:true"],
        "tmpfs": ["/tmp:rw,noexec,nosuid,nodev,size=16m"],
        "restart": "no",
        "environment": {"HOME": "/var/lib/hermes", "HERMES_HOME": "/var/lib/hermes"},
        "volumes": [
            {
                "type": "bind",
                "source": "${TAI_SUPERVISOR_SNAPSHOT:?prepare an approved sanitized snapshot}",
                "target": "/run/tai/snapshot.json",
                "read_only": True,
            },
            {
                "type": "bind",
                "source": "${HERMES_SUPERVISOR_HOME:?prepare a private isolated Hermes profile directory}",
                "target": "/var/lib/hermes",
            },
            {
                "type": "bind",
                "source": "${HERMES_SUPERVISOR_CONFIG:?prepare a reviewed isolated Hermes config}",
                "target": "/var/lib/hermes/config.yaml",
                "read_only": True,
            },
            {
                "type": "bind",
                "source": "${HERMES_SUPERVISOR_RUN_DIR:?prepare an empty private run directory}",
                "target": "/run/supervisor",
            },
        ],
    }


class HermesRunner:
    """Validate policy, reserve budget, run one isolated Hermes container, and settle usage."""

    def __init__(self, store: SupervisorStore, config: RunnerConfig):
        self.store = store
        self.config = config

    def _prepare(self, policy: BudgetPolicy) -> _Prepared:
        if self.config.mode != "paper":
            raise _configuration_error("paper_mode_required")
        if not isinstance(self.config.image, str) or _IMAGE.fullmatch(self.config.image) is None:
            raise _configuration_error("image_digest_required")
        if os.name != "posix" or not hasattr(os, "getuid") or os.getuid() == 0:
            raise _configuration_error("unprivileged_posix_host_required")
        if any(not ch.isprintable() or ch in "\r\n" for ch in policy.provider + policy.model):
            raise _configuration_error("provider_model_invalid")

        compose_file = _regular_file(self.config.compose_file, code="compose_policy_invalid")
        snapshot_path = _regular_file(
            self.config.snapshot_path,
            code="snapshot_not_current",
            max_bytes=_MAX_SNAPSHOT_BYTES,
        )
        hermes_config = _regular_file(self.config.hermes_config, code="mcp_policy_invalid")
        profile_home = _private_directory(
            self.config.profile_home,
            code="hermes_profile_not_private",
        )
        run_root = _private_directory(self.config.run_root, code="run_directory_not_private")
        if hermes_config.parent != profile_home or hermes_config.name != "config.yaml":
            raise _configuration_error("mcp_policy_invalid")
        if (
            profile_home == run_root
            or profile_home in run_root.parents
            or run_root in profile_home.parents
        ):
            raise _configuration_error("profile_run_directory_overlap")

        try:
            snapshot = SupervisorSnapshot.model_validate_json(
                snapshot_path.read_text(encoding="utf-8")
            )
        except (OSError, UnicodeError, ValueError):
            raise _configuration_error("snapshot_not_current") from None
        execution_source = next(
            (source for source in snapshot.sources if source.name == "execution_store"), None
        )
        if (
            snapshot.mode != self.config.mode
            or snapshot.account_scope != "bound"
            or snapshot.audit_integrity != "valid"
            or snapshot.watch_summary is None
            or execution_source is None
            or execution_source.freshness != "fresh"
        ):
            raise _configuration_error("snapshot_not_current")

        hermes_policy = _load_yaml(hermes_config, code="mcp_policy_invalid")
        if hermes_policy != _expected_hermes_config():
            raise _configuration_error("mcp_policy_invalid")
        compose_policy = _load_yaml(compose_file, code="compose_policy_invalid")
        if (
            not isinstance(compose_policy, dict)
            or set(compose_policy) != {"services"}
            or not isinstance(compose_policy.get("services"), dict)
            or set(compose_policy["services"]) != {"hermes-supervisor"}
            or compose_policy["services"]["hermes-supervisor"] != _expected_compose()
        ):
            raise _configuration_error("compose_policy_invalid")

        return _Prepared(
            compose_file=compose_file,
            snapshot_path=snapshot_path,
            hermes_config=hermes_config,
            profile_home=profile_home,
            run_root=run_root,
            snapshot=snapshot,
        )

    @staticmethod
    def _compose_base(prepared: _Prepared, project_name: str) -> list[str]:
        return [
            "docker",
            "compose",
            "--project-name",
            project_name,
            "-f",
            str(prepared.compose_file),
            "--profile",
            "pilot",
        ]

    def _environment(
        self,
        prepared: _Prepared,
        run_directory: Path,
        policy: BudgetPolicy,
    ) -> dict[str, str]:
        environment = {key: os.environ[key] for key in _DOCKER_ENV if key in os.environ}
        environment.setdefault("PATH", "/usr/bin:/bin")
        environment["HERMES_SUPERVISOR_IMAGE"] = self.config.image
        environment["TAI_SUPERVISOR_SNAPSHOT"] = str(prepared.snapshot_path)
        environment["HERMES_SUPERVISOR_CONFIG"] = str(prepared.hermes_config)
        environment["HERMES_SUPERVISOR_HOME"] = str(prepared.profile_home)
        environment["HERMES_SUPERVISOR_RUN_DIR"] = str(run_directory)
        environment["HERMES_PROVIDER"] = policy.provider
        environment["HERMES_MODEL"] = policy.model
        environment["HERMES_UID"] = str(os.getuid())
        environment["HERMES_GID"] = str(os.getgid())
        return environment

    def run_once(self, task_id: str, policy: BudgetPolicy) -> RunResult:
        prepared = self._prepare(policy)
        try:
            run_directory = Path(tempfile.mkdtemp(prefix="hermes-run-", dir=prepared.run_root))
            os.chmod(run_directory, 0o700)
        except OSError:
            raise RunnerExecutionError("run_directory_unavailable") from None

        try:
            reservation = self.store.reserve(task_id, policy)
        except BaseException:
            self._remove_run_directory(run_directory)
            raise

        project_name = f"tai-supervisor-{reservation.run_id.replace('-', '')[:20]}"
        command = self._compose_base(prepared, project_name) + [
            "run",
            "--rm",
            "--pull",
            "never",
            "--no-deps",
            "hermes-supervisor",
        ]
        environment = self._environment(prepared, run_directory, policy)
        started = False
        started_monotonic: float | None = None

        def on_started() -> None:
            nonlocal started, started_monotonic
            started = True
            started_monotonic = time.monotonic()
            self.store.mark_started(reservation.run_id)

        process: ProcessOutcome | None = None
        try:
            process = self._run_compose(
                command,
                env=environment,
                cwd=prepared.compose_file.parent,
                timeout=policy.max_task_duration_seconds,
                on_started=on_started,
            )
            if not started:
                on_started()
        except Exception:
            duration = (
                max(0.0, time.monotonic() - started_monotonic)
                if started_monotonic is not None
                else 0.0
            )
            if started:
                status = self.store.settle(
                    reservation.run_id,
                    None,
                    duration_seconds=duration,
                )
                result = RunResult(
                    run_id=reservation.run_id,
                    status=status,
                    output="",
                    returncode=None,
                    timed_out=False,
                    usage=None,
                )
            else:
                self.store.release_unstarted(reservation.run_id)
                result = RunResult(
                    run_id=reservation.run_id,
                    status="not_started",
                    output="",
                    returncode=None,
                    timed_out=False,
                    usage=None,
                )
        else:
            assert process is not None and started_monotonic is not None
            duration = max(0.0, time.monotonic() - started_monotonic)
            usage: UsageReport | None
            try:
                usage = read_usage_file(run_directory / "usage.json")
            except UsageReportError:
                usage = None
            if usage is not None and (
                (process.returncode == 0 and usage.outcome != "completed")
                or (process.returncode not in {None, 0} and usage.outcome == "completed")
            ):
                usage = None
            status = self.store.settle(
                reservation.run_id,
                usage,
                duration_seconds=duration,
            )
            result = RunResult(
                run_id=reservation.run_id,
                status=status,
                output=process.stdout[:_MAX_OUTPUT_BYTES],
                returncode=process.returncode,
                timed_out=process.timed_out,
                usage=usage,
            )

        if not self._remove_run_directory(run_directory):
            return RunResult(
                run_id=result.run_id,
                status="cleanup_failed",
                output=result.output,
                returncode=result.returncode,
                timed_out=result.timed_out,
                usage=result.usage,
            )
        return result

    @staticmethod
    def _harden_tree(path: Path) -> None:
        with os.scandir(path) as entries:
            for entry in entries:
                child = Path(entry.path)
                if entry.is_symlink():
                    continue
                if entry.is_dir(follow_symlinks=False):
                    os.chmod(child, 0o700)
                    HermesRunner._harden_tree(child)
                else:
                    os.chmod(child, 0o600)

    @classmethod
    def _remove_run_directory(cls, path: Path) -> bool:
        try:
            if path.is_symlink():
                path.unlink()
            elif path.exists():
                os.chmod(path, 0o700)
                cls._harden_tree(path)
                shutil.rmtree(path)
        except OSError:
            return False
        return True

    def _run_compose(
        self,
        command: list[str],
        *,
        env: dict[str, str],
        cwd: Path,
        timeout: int,
        on_started: Callable[[], None],
    ) -> ProcessOutcome:
        try:
            process = subprocess.Popen(
                command,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT,
                bufsize=0,
                start_new_session=True,
            )
        except OSError:
            raise RunnerExecutionError("compose_unavailable") from None

        captured = bytearray()

        def drain_output() -> None:
            assert process.stdout is not None
            while True:
                try:
                    chunk = os.read(process.stdout.fileno(), 8192)
                except OSError:
                    return
                if not chunk:
                    return
                remaining = _MAX_OUTPUT_BYTES - len(captured)
                if remaining > 0:
                    captured.extend(chunk[:remaining])

        reader = threading.Thread(target=drain_output, daemon=True)
        reader.start()
        try:
            on_started()
        except Exception:
            self._stop_process(process)
            reader.join(timeout=2)
            self._cleanup_compose(command, env=env, cwd=cwd)
            raise

        timed_out = False
        try:
            returncode = process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            self._stop_process(process)
            returncode = process.returncode
            self._cleanup_compose(command, env=env, cwd=cwd)
        reader.join(timeout=2)
        if process.stdout is not None:
            process.stdout.close()
        output = captured.decode("utf-8", errors="replace")
        return ProcessOutcome(returncode=returncode, stdout=output, timed_out=timed_out)

    @staticmethod
    def _stop_process(process: subprocess.Popen) -> None:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGTERM)
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            with suppress(ProcessLookupError):
                os.killpg(process.pid, signal.SIGKILL)
            process.wait()

    @staticmethod
    def _cleanup_compose(command: list[str], *, env: dict[str, str], cwd: Path) -> None:
        down_command = command[: command.index("run")] + [
            "down",
            "--remove-orphans",
            "--timeout",
            "1",
        ]
        with suppress(OSError, subprocess.TimeoutExpired):
            subprocess.run(
                down_command,
                cwd=cwd,
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=5,
                check=False,
                start_new_session=True,
            )
