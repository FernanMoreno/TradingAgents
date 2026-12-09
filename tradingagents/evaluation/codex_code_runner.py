"""Codex CLI runner restricted to the isolated Trade Republic scenario MCP."""

from __future__ import annotations

import contextlib
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any


class CodexRunnerError(RuntimeError):
    """The configured Codex invocation could not complete safely."""


_TOOL_NAMES = (
    "tr_account_snapshot",
    "tr_watchlists",
    "tr_search",
    "tr_instrument",
    "tr_quote",
    "tr_candles",
    "tr_analyze",
    "tr_research_news",
    "tr_company_context",
    "tr_research_bundle",
    "tr_orders",
    "tr_decision_context",
    "tr_record_decision",
    "tr_preview_order",
    "tr_request_order",
    "tr_request_cancel_order",
)
_USAGE_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "cache_write_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
)
_DISABLED_FEATURES = (
    "shell_tool",
    "unified_exec",
    "apps",
    "plugins",
    "view_image",
    "computer_use",
    "browser_use",
    "browser_use_external",
    "browser_use_full_cdp_access",
    "in_app_browser",
    "shell_snapshot",
    "image_generation",
    "image_generation_animation",
    "memories",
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
    path.write_text(value, encoding="utf-8")
    with contextlib.suppress(OSError):
        path.chmod(0o600)


def _write_private_json(path: Path, value: Any) -> None:
    _write_private_text(path, json.dumps(_jsonable(value), sort_keys=True, separators=(",", ":")) + "\n")


def _sanitized_environment() -> dict[str, str]:
    env = os.environ.copy()
    secret_markers = (
        "TRADINGAGENTS_TR",
        "TRADE_REPUBLIC",
        "ALPACA",
        "BROKER_SESSION",
        "API_KEY",
        "ACCESS_TOKEN",
        "REFRESH_TOKEN",
        "AUTH_TOKEN",
        "PASSWORD",
        "SECRET_KEY",
    )
    for key in list(env):
        if any(marker in key.upper() for marker in secret_markers):
            env.pop(key, None)
    return env


def _operator_instructions(root: Path) -> str:
    path = root / ".claude" / "agents" / "traderepublic_operator.md"
    try:
        content = path.read_text(encoding="utf-8")
    except OSError:
        return "Actúa como gestor independiente y usa solo los datos disponibles del MCP simulado."
    if content.startswith("---"):
        parts = content.split("---", 2)
        if len(parts) == 3:
            content = parts[2]
    return content.strip()


def _usage(value: Any) -> dict[str, int] | None:
    if value is None:
        return None
    if not isinstance(value, dict):
        raise CodexRunnerError("Codex returned invalid token usage")
    output: dict[str, int] = {}
    for field in _USAGE_FIELDS:
        count = value.get(field, 0)
        if type(count) is not int or count < 0:
            raise CodexRunnerError("Codex returned invalid token usage")
        output[field] = count
    return output


def _safe_item_type(value: Any) -> str:
    if not isinstance(value, str):
        return "missing"
    safe = "".join(
        character for character in value
        if character.isascii() and (character.isalnum() or character in "_.-")
    )
    return safe[:64] or "unknown"


def _summarize_stream(stdout: str) -> dict[str, Any]:
    final = None
    usage = None
    provider_model_id = None
    tool_calls: list[dict[str, Any]] = []
    for line in stdout.splitlines():
        try:
            event = json.loads(line)
        except json.JSONDecodeError:
            raise CodexRunnerError("Codex returned an invalid JSONL event") from None
        if not isinstance(event, dict):
            raise CodexRunnerError("Codex returned an invalid JSONL event")
        event_type = event.get("type")
        if isinstance(event_type, str) and event_type.startswith("item."):
            item = event.get("item")
            if not isinstance(item, dict):
                raise CodexRunnerError("Codex returned an invalid item event")
            item_type = item.get("type")
            if item_type in {"reasoning", "todo_list"}:
                # Codex emits these non-action metadata items in JSON mode. Never
                # retain their contents in the simulation trace or final response.
                continue
            if item_type == "agent_message":
                if event_type == "item.completed":
                    text = item.get("text")
                    if isinstance(text, str):
                        final = text
            elif item_type == "mcp_tool_call":
                server = item.get("server")
                tool = item.get("tool")
                if server != "trade_republic" or tool not in _TOOL_NAMES:
                    raise CodexRunnerError("Codex attempted an unexpected tool event")
                if event_type == "item.completed":
                    status = item.get("status")
                    if not isinstance(status, str) or status not in {"completed", "failed"}:
                        raise CodexRunnerError("Codex returned an invalid MCP call status")
                    rendered = json.dumps(
                        _jsonable(item.get("result")), sort_keys=True,
                        separators=(",", ":"), ensure_ascii=False,
                    )
                    arguments = item.get("arguments", {})
                    if not isinstance(arguments, dict):
                        raise CodexRunnerError("Codex returned invalid MCP arguments")
                    tool_calls.append({
                        "name": f"mcp__trade_republic__{tool}",
                        "status": status,
                        "input": _jsonable(arguments),
                        "result_sha256": hashlib.sha256(rendered.encode("utf-8")).hexdigest(),
                        "result_characters": len(rendered),
                    })
            else:
                raise CodexRunnerError(
                    "Codex emitted an unexpected tool event "
                    f"(item type {_safe_item_type(item_type)})"
                )
        elif event_type == "turn.completed":
            usage = _usage(event.get("usage"))
            model_id = event.get("model")
            if isinstance(model_id, str) and model_id.strip():
                provider_model_id = model_id.strip()
        elif event_type in {"turn.failed", "error"}:
            raise CodexRunnerError("Codex evaluation turn failed")

    return {
        "response": str(final or ""),
        "cost_usd": None,
        "cost_reported": False,
        "usage": usage,
        "tool_calls": tool_calls,
        "provider_model_id": provider_model_id,
    }


class CodexCodeRunner:
    """Run one Codex turn with only the blind historical Trade Republic MCP."""

    def __init__(self, executable: str = "codex", timeout_seconds: int = 900):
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
        model: str = "gpt-6-luna",
        effort: str = "high",
        max_budget_usd: float | None = None,
    ) -> dict[str, Any]:
        if max_budget_usd is not None:
            raise CodexRunnerError("Codex runner does not accept a USD cost ceiling")
        binary = shutil.which(self.executable)
        if binary is None:
            raise CodexRunnerError(f"Codex CLI executable is unavailable: {self.executable}")
        root = Path(__file__).resolve().parents[2]
        step_dir = Path(workdir).expanduser().resolve()
        step_dir.mkdir(parents=True, exist_ok=True)
        scenario = Path(scenario_path).expanduser().resolve()
        state_path = step_dir / "portfolio-state.json"
        instructions_path = step_dir / "operator-instructions.md"
        _write_private_json(state_path, portfolio_state)
        _write_private_text(instructions_path, _operator_instructions(root) + "\n")

        mcp_args = [
            "-m", "tradingagents.traderepublic_sim_mcp_server",
            "--scenario", str(scenario),
            "--blind",
            "--as-of", as_of,
            "--portfolio-state", str(state_path),
            "--order-log", str(Path(order_log_path).expanduser().resolve()),
            "--decision-journal", str(Path(decision_journal_path).expanduser().resolve()),
            "--defer-fills",
        ]
        python_path = os.pathsep.join(
            value for value in (str(root), os.environ.get("PYTHONPATH", "")) if value
        )
        mcp_config = (
            "mcp_servers.trade_republic={"
            f" command = {json.dumps(sys.executable)},"
            f" args = {json.dumps(mcp_args)},"
            f" cwd = {json.dumps(str(root))},"
            f" env = {{ PYTHONPATH = {json.dumps(python_path)} }},"
            " required = true,"
            ' default_tools_approval_mode = "auto",'
            # Only the local simulator's state-writing tools bypass interactive approvals.
            " tools = {"
            ' tr_record_decision = { approval_mode = "approve" },'
            ' tr_request_order = { approval_mode = "approve" },'
            ' tr_request_cancel_order = { approval_mode = "approve" }'
            " },"
            f" enabled_tools = {json.dumps(list(_TOOL_NAMES))}"
            " }"
        )
        command = [
            binary,
            "exec",
            "--json",
            "--ephemeral",
            "--ignore-user-config",
            "--skip-git-repo-check",
            "--sandbox", "read-only",
            "-C", str(step_dir),
            "--model", model,
            "--enable", "code_mode_host",
        ]
        for feature in _DISABLED_FEATURES:
            command.extend(("--disable", feature))
        for setting in (
            f"mcp_servers.trade_republic={mcp_config.split('=', 1)[1]}",
            f"model_reasoning_effort={json.dumps(effort)}",
            f"model_instructions_file={json.dumps(str(instructions_path))}",
            'approval_policy="never"',
            'web_search="disabled"',
            "tools.web_search=false",
            "memories.use_memories=false",
            "memories.generate_memories=false",
            "skills.include_instructions=false",
            "skills.bundled.enabled=false",
        ):
            command.extend(("--config", setting))
        command.append(prompt)

        started = time.monotonic()
        try:
            completed = subprocess.run(
                command,
                cwd=step_dir,
                env=_sanitized_environment(),
                text=True,
                capture_output=True,
                timeout=self.timeout_seconds,
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise CodexRunnerError("Codex evaluation turn timed out") from None
        except OSError as exc:
            raise CodexRunnerError(f"Codex CLI could not be started ({type(exc).__name__})") from None
        duration = time.monotonic() - started
        result = _summarize_stream(completed.stdout)
        if completed.returncode != 0:
            raise CodexRunnerError(f"Codex evaluation turn failed (exit {completed.returncode})")
        if not result["response"]:
            raise CodexRunnerError("Codex returned no final response")
        return {
            **result,
            "turn_status": "completed",
            "duration_seconds": duration,
            "model": model,
            "effort": effort,
        }
