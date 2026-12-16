"""OpenCode CLI runner restricted to the isolated Trade Republic scenario MCP."""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import sys
from contextlib import suppress
from pathlib import Path
from typing import Any

from tradingagents.evaluation.operator_manifest import load_operator_manifest
from tradingagents.evaluation.process_stream import JsonlProcessError, stream_jsonl_process


class OpenCodeRunnerError(RuntimeError):
    """The configured OpenCode invocation could not complete safely."""


_MANIFEST = load_operator_manifest()
_TOOL_NAMES = frozenset(_MANIFEST["tools"])
_SIMULATION_SERVER = _MANIFEST["servers"]["simulation"]
_OPENCODE_SERVER = "".join(
    character if character.isalnum() or character in "_-" else "_"
    for character in _SIMULATION_SERVER
)
_USAGE_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
)


def _jsonable(value: Any) -> Any:
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    if hasattr(value, "as_tuple"):
        return str(value)
    return value


def _write_private_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")
    with suppress(OSError):
        path.chmod(0o600)


def _write_private_json(path: Path, value: Any) -> None:
    _write_private_text(
        path,
        json.dumps(_jsonable(value), sort_keys=True, separators=(",", ":")) + "\n",
    )


def _sanitized_environment() -> dict[str, str]:
    env = os.environ.copy()
    secret_markers = (
        "TRADINGAGENTS_TR",
        "TRADE_REPUBLIC",
        "ALPACA",
        "BROKER_SESSION",
        "ACCESS_TOKEN",
        "REFRESH_TOKEN",
        "AUTH_TOKEN",
        "PASSWORD",
        "SECRET_KEY",
    )
    for key in list(env):
        upper = key.upper()
        if upper.startswith("OPENCODE_") or any(marker in upper for marker in secret_markers):
            env.pop(key, None)
    return env


def _operator_instructions(root: Path) -> str:
    path = root / "docs" / "traderepublic_operator.md"
    try:
        return path.read_text(encoding="utf-8").strip()
    except OSError:
        return "Analiza la cuenta simulada y usa solo las herramientas MCP permitidas."


def _usage(value: Any) -> dict[str, int] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise OpenCodeRunnerError("OpenCode returned invalid token usage")
    result: dict[str, int] = {}
    for field in _USAGE_FIELDS:
        count = value.get(field, 0)
        if type(count) is not int or count < 0:
            raise OpenCodeRunnerError("OpenCode returned invalid token usage")
        result[field] = count
    return result


class _OpenCodeStreamParser:
    """Validate OpenCode JSONL and retain only safe tool summaries."""

    def __init__(self, progress_callback=None, server_name: str = _SIMULATION_SERVER):
        self.final: str | None = None
        self.usage: dict[str, int] | None = None
        self.cost: float | None = None
        self.session_id: str | None = None
        self.tool_calls: list[dict[str, Any]] = []
        self.progress_callback = progress_callback
        self.server_name = server_name

    def _progress(self, event_type: str, **fields: Any) -> None:
        if self.progress_callback is None:
            return
        with suppress(Exception):
            self.progress_callback({"type": event_type, **fields})

    def consume(self, line: str) -> None:
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            raise OpenCodeRunnerError("OpenCode returned an invalid JSONL event") from None
        if not isinstance(event, dict) or not isinstance(event.get("type"), str):
            raise OpenCodeRunnerError("OpenCode returned an invalid JSONL event")
        event_type = event["type"]
        session_id = event.get("sessionID")
        if isinstance(session_id, str) and session_id:
            self.session_id = session_id
        part = event.get("part", {})
        if not isinstance(part, dict):
            raise OpenCodeRunnerError("OpenCode returned an invalid event part")

        if event_type == "text":
            text = part.get("text")
            if not isinstance(text, str):
                raise OpenCodeRunnerError("OpenCode returned invalid text output")
            self.final = text
            return
        if event_type == "reasoning":
            return
        if event_type == "tool_use":
            tool_name = part.get("tool")
            server_key = "".join(
                character if character.isalnum() or character in "_-" else "_"
                for character in self.server_name
            )
            prefix = f"{server_key}_"
            if not isinstance(tool_name, str) or not tool_name.startswith(prefix):
                raise OpenCodeRunnerError("OpenCode attempted an unexpected tool event")
            tool = tool_name.removeprefix(prefix)
            if tool not in _TOOL_NAMES:
                raise OpenCodeRunnerError("OpenCode attempted an unexpected tool event")
            state = part.get("state", {})
            if not isinstance(state, dict):
                raise OpenCodeRunnerError("OpenCode returned invalid tool state")
            raw_status = state.get("status")
            if raw_status not in {"completed", "error"}:
                raise OpenCodeRunnerError("OpenCode returned an invalid MCP call status")
            arguments = state.get("input", {})
            if not isinstance(arguments, dict):
                raise OpenCodeRunnerError("OpenCode returned invalid MCP arguments")
            rendered = json.dumps(
                _jsonable(state.get("output")), sort_keys=True,
                separators=(",", ":"), ensure_ascii=False,
            )
            timing = state.get("time", {})
            duration = None
            if isinstance(timing, dict):
                started, ended = timing.get("start"), timing.get("end")
                if (isinstance(started, (int, float)) and not isinstance(started, bool)
                        and isinstance(ended, (int, float)) and not isinstance(ended, bool)):
                    duration = max(0.0, (ended - started) / 1000)
            name = f"mcp__{self.server_name}__{tool}"
            summary = {
                "name": name,
                "status": "failed" if raw_status == "error" else "completed",
                "input": _jsonable(arguments),
                "result_sha256": hashlib.sha256(rendered.encode("utf-8")).hexdigest(),
                "result_characters": len(rendered),
            }
            if duration is not None:
                summary["duration_seconds"] = duration
            self.tool_calls.append(summary)
            self._progress("tool_started", tool=name)
            self._progress(
                "tool_completed", tool=name, status=summary["status"],
                tool_count=len(self.tool_calls), **(
                    {"duration_seconds": duration} if duration is not None else {}
                ),
            )
            return
        if event_type == "step_finish":
            tokens = part.get("tokens")
            if isinstance(tokens, dict):
                cache = tokens.get("cache", {})
                cache = cache if isinstance(cache, dict) else {}
                usage = {
                    "input_tokens": tokens.get("input", 0),
                    "cached_input_tokens": cache.get("read", 0),
                    "cache_write_input_tokens": cache.get("write", 0),
                    "output_tokens": tokens.get("output", 0),
                    "reasoning_output_tokens": tokens.get("reasoning", 0),
                }
                parsed = _usage(usage)
                if self.usage is None:
                    self.usage = parsed
                else:
                    self.usage = {
                        key: self.usage[key] + parsed[key]
                        for key in _USAGE_FIELDS
                    }
            cost = part.get("cost")
            if (isinstance(cost, (int, float)) and not isinstance(cost, bool)
                    and cost >= 0):
                self.cost = (self.cost or 0.0) + float(cost)
            return
        if event_type == "error":
            raise OpenCodeRunnerError("OpenCode evaluation turn failed")
        if event_type not in {"step_start", "step-finish", "message_start"}:
            raise OpenCodeRunnerError("OpenCode returned an unexpected event type")

    def result(self) -> dict[str, Any]:
        return {
            "response": self.final or "",
            "cost_usd": self.cost,
            "cost_reported": self.cost is not None,
            "usage": self.usage,
            "tool_calls": self.tool_calls,
            "provider_model_id": None,
            "session_id": self.session_id,
        }


def _summarize_stream(stdout: str) -> dict[str, Any]:
    parser = _OpenCodeStreamParser()
    for line in stdout.splitlines():
        parser.consume(line)
    return parser.result()


class OpenCodeRunner:
    """Run one headless OpenCode turn with only the blind scenario MCP."""

    def __init__(self, executable: str = "opencode", timeout_seconds: int = 900):
        self.executable = executable
        self.timeout_seconds = timeout_seconds

    def run(
        self,
        prompt: str,
        *,
        scenario_path: str | Path,
        as_of: str,
        portfolio_state: dict[str, Any],
        order_log_path: str | Path,
        decision_journal_path: str | Path,
        workdir: str | Path,
        model: str = "openai/gpt-6.1",
        effort: str = "high",
        max_budget_usd: float | None = None,
        progress_callback=None,
    ) -> dict[str, Any]:
        if max_budget_usd is not None:
            raise OpenCodeRunnerError("OpenCode runner does not enforce a USD cost ceiling")
        binary = shutil.which(self.executable)
        if binary is None:
            raise OpenCodeRunnerError(f"OpenCode CLI executable is unavailable: {self.executable}")
        root = Path(__file__).resolve().parents[2]
        step_dir = Path(workdir).expanduser().resolve()
        step_dir.mkdir(parents=True, exist_ok=True)
        scenario = Path(scenario_path).expanduser().resolve()
        state_path = step_dir / "portfolio-state.json"
        order_path = Path(order_log_path).expanduser().resolve()
        journal_path = Path(decision_journal_path).expanduser().resolve()
        _write_private_json(state_path, portfolio_state)

        mcp_command = [
            sys.executable,
            "-m", "tradingagents.mcp_launcher",
            "tradingagents.traderepublic_sim_mcp_server",
            "--scenario", str(scenario),
            "--blind",
            "--as-of", as_of,
            "--portfolio-state", str(state_path),
            "--order-log", str(order_path),
            "--decision-journal", str(journal_path),
            "--defer-fills",
        ]
        env = {
            "PYTHONPATH": os.pathsep.join(
                value for value in (str(root), os.environ.get("PYTHONPATH", "")) if value
            ),
            "TRADINGAGENTS_MCP_CLIENT": "opencode",
        }
        config = {
            "$schema": "https://opencode.ai/config.json",
            "mcp": {
                "servers": {
                    _SIMULATION_SERVER: {
                        "type": "local",
                        "command": mcp_command,
                        "cwd": str(root),
                        "environment": env,
                        "codemode": False,
                    }
                }
            },
        }
        _write_private_json(step_dir / "opencode.json", config)
        server_tools = [f"{_OPENCODE_SERVER}_{tool}" for tool in _TOOL_NAMES]
        permissions = [
            {"action": "*", "resource": "*", "effect": "deny"},
            *(
                {"action": tool, "resource": "*", "effect": "allow"}
                for tool in server_tools
            ),
        ]
        agent = (
            "---\n"
            "description: Restricted Trade Republic simulation operator\n"
            "mode: primary\n"
            f"permissions: {json.dumps(permissions, ensure_ascii=False)}\n"
            "---\n\n"
            + _operator_instructions(root)
            + "\n"
        )
        _write_private_text(step_dir / ".opencode" / "agents" / "traderepublic_operator.md", agent)

        command = [
            binary,
            "run",
            "--format", "json",
            "--agent", "traderepublic_operator",
            "--model", model,
            prompt,
        ]
        parser = _OpenCodeStreamParser(progress_callback)
        isolated_home = step_dir / ".home"
        isolated_home.mkdir(parents=True, exist_ok=True)
        process_environment = _sanitized_environment()
        process_environment.update({
            "HOME": str(isolated_home),
            "XDG_CONFIG_HOME": str(step_dir / ".xdg-config"),
            "XDG_DATA_HOME": str(step_dir / ".xdg-data"),
            "XDG_STATE_HOME": str(step_dir / ".xdg-state"),
            "XDG_CACHE_HOME": str(step_dir / ".xdg-cache"),
        })

        def heartbeat(elapsed: float) -> None:
            if progress_callback is not None:
                with suppress(Exception):
                    progress_callback({"type": "turn_running", "elapsed_seconds": elapsed})

        try:
            outcome = stream_jsonl_process(
                command,
                cwd=step_dir,
                env=process_environment,
                timeout_seconds=self.timeout_seconds,
                on_line=parser.consume,
                on_heartbeat=heartbeat,
            )
        except JsonlProcessError as exc:
            raise OpenCodeRunnerError(f"OpenCode {exc}") from None
        if outcome.returncode != 0:
            raise OpenCodeRunnerError(
                f"OpenCode evaluation turn failed (exit {outcome.returncode})"
            )
        result = parser.result()
        if not result["response"]:
            raise OpenCodeRunnerError("OpenCode returned no final response")
        return {
            **result,
            "turn_status": "completed",
            "duration_seconds": outcome.duration_seconds,
            "model": model,
            "effort": effort,
        }
