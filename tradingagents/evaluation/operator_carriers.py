"""Bounded headless carriers for owner-scheduled Trade Republic sessions."""

from __future__ import annotations

import json
import os
import shutil
import sys
import tempfile
import time
from contextlib import suppress
from pathlib import Path
from typing import Any

from tradingagents.evaluation.operator_manifest import load_operator_manifest
from tradingagents.evaluation.process_stream import JsonlProcessError, stream_jsonl_process


class OperatorCarrierError(RuntimeError):
    """A scheduled client could not run within its isolated MCP contract."""


_CLIENT_NAMES = {
    "claude": "claude_code",
    "codex": "codex",
    "opencode": "opencode",
}
_DISABLED_CODEX_FEATURES = (
    "shell_tool", "unified_exec", "apps", "plugins", "view_image", "computer_use",
    "browser_use", "browser_use_external", "browser_use_full_cdp_access",
    "in_app_browser", "shell_snapshot", "image_generation", "image_generation_animation",
    "memories",
)


def _private_json(path: Path, value: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=False) + "\n",
        encoding="utf-8",
    )
    with suppress(OSError):
        path.chmod(0o600)


def _private_text(path: Path, value: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(value, encoding="utf-8")
    with suppress(OSError):
        path.chmod(0o600)


def _client_environment() -> dict[str, str]:
    """Pass only client home and process discovery; server secrets stay server-side."""
    return {
        key: os.environ[key]
        for key in ("HOME", "PATH", "LANG")
        if isinstance(os.environ.get(key), str)
    }


def _server_environment(client: str, tier: str, lease: dict) -> dict[str, str]:
    root = Path(__file__).resolve().parents[2]
    env = {
        "TRADINGAGENTS_MCP_CLIENT": _CLIENT_NAMES[client],
        "TRADINGAGENTS_MCP_TIER": tier,
        "TRADINGAGENTS_TR_SESSION_STORE": "keyring",
        "TRADINGAGENTS_OPERATOR_SCHEDULED": "1",
        "TRADINGAGENTS_OPERATOR_LEASE_SCOPE": lease["scope_id"],
        "TRADINGAGENTS_OPERATOR_LEASE_ID": lease["lease_id"],
        "TRADINGAGENTS_OPERATOR_LEASE_TOKEN": lease["token"],
        "TRADINGAGENTS_OPERATOR_LEASE_FENCE": str(lease["fencing_token"]),
        "PYTHONPATH": str(root),
    }
    execution_home = os.environ.get("TRADINGAGENTS_EXEC_HOME")
    if execution_home:
        env["TRADINGAGENTS_EXEC_HOME"] = str(Path(execution_home).expanduser().resolve())
    return env


def _server_command() -> list[str]:
    return [
        sys.executable, "-m", "tradingagents.mcp_launcher",
        "tradingagents.traderepublic_mcp_server",
    ]


def _scheduled_prompt(mandate, prompt: str) -> str:
    root = Path(__file__).resolve().parents[2]
    instructions_path = root / "docs" / "traderepublic_operator.md"
    instructions = instructions_path.read_text(encoding="utf-8")
    return (
        f"{instructions}\n\n"
        "Scheduled session contract:\n"
        f"- Mandate ID: {mandate.mandate_id}\n"
        f"- Maximum session: {mandate.max_session_minutes} minutes.\n"
        "- Use only the configured Trade Republic MCP tools.\n"
        "- Check the current mandate and account context before acting.\n"
        "- Stop if the session lease is lost, the mandate expires, or evidence is stale.\n"
        "- Record one concise structured decision, including a hold when no action qualifies.\n"
        "- Never claim an order was filled from an agent assertion.\n\n"
        f"Wake request: {prompt.strip()}\n"
    )


def _codex_mcp_value(server: str, root: Path, env: dict[str, str], tools: list[str]) -> str:
    args = ["-m", "tradingagents.mcp_launcher", "tradingagents.traderepublic_mcp_server"]
    py_path = env["PYTHONPATH"]
    server_env = {key: value for key, value in env.items() if key != "PYTHONPATH"}
    server_env["PYTHONPATH"] = py_path
    toml_env = ", ".join(
        f"{json.dumps(key)} = {json.dumps(value)}" for key, value in server_env.items()
    )
    return (
        f"mcp_servers.{server}={{"
        f" command = {json.dumps(sys.executable)},"
        f" args = {json.dumps(args)},"
        f" cwd = {json.dumps(str(root))},"
        f" env = {{ {toml_env} }},"
        " required = true,"
        ' default_tools_approval_mode = "auto",'
        " tools = {"
        ' tr_record_decision = { approval_mode = "approve" },'
        ' tr_request_order = { approval_mode = "approve" },'
        ' tr_request_cancel_order = { approval_mode = "approve" }'
        " },"
        f" enabled_tools = {json.dumps(tools)}"
        " }"
    )


class ScheduledOperatorCarrier:
    """Run one Claude Code, Codex, or OpenCode turn against the live MCP server."""

    def __init__(
        self, client: str, *, executable: str | None = None,
        server_tier: str = "stage", timeout_seconds: float = 900,
        provider_call_limit: int = 120,
    ):
        if client not in _CLIENT_NAMES:
            raise ValueError("unsupported operator carrier")
        manifest = load_operator_manifest()
        if server_tier not in manifest["tiers"]:
            raise ValueError("unsupported operator server tier")
        if (isinstance(timeout_seconds, bool) or not isinstance(timeout_seconds, (int, float))
                or timeout_seconds <= 0):
            raise ValueError("operator carrier timeout must be positive")
        if type(provider_call_limit) is not int or provider_call_limit < 1:
            raise ValueError("operator provider quota must be a positive integer")
        self.client = client
        self.executable = executable or client
        self.server_tier = server_tier
        self.timeout_seconds = float(timeout_seconds)
        self.provider_call_limit = provider_call_limit

    def _command(self, binary: str, root: Path, workdir: Path, server: str,
                 tools: list[str], server_env: dict[str, str], prompt: str,
                 model: str, effort: str) -> list[str]:
        server_command = _server_command()
        if self.client == "claude":
            config_path = workdir / "claude-mcp.json"
            _private_json(config_path, {
                "mcpServers": {server: {
                    "command": server_command[0],
                    "args": server_command[1:],
                    "cwd": str(root),
                    "env": server_env,
                }},
            })
            return [
                binary, "--print", "--tools", "", "--allowedTools",
                *(f"mcp__{server}__{tool}" for tool in tools),
                "--strict-mcp-config", "--mcp-config", str(config_path),
                "--model", model, "--effort", effort,
                "--no-session-persistence", "--output-format", "stream-json", "--verbose",
                prompt,
            ]
        if self.client == "codex":
            command = [
                binary, "exec", "--json", "--ephemeral", "--ignore-user-config",
                "--skip-git-repo-check", "--sandbox", "read-only", "-C", str(workdir),
                "--model", model,
            ]
            for feature in _DISABLED_CODEX_FEATURES:
                command.extend(("--disable", feature))
            for setting in (
                _codex_mcp_value(server, root, server_env, tools),
                f"model_reasoning_effort={json.dumps(effort)}",
                'approval_policy="never"', 'web_search="disabled"',
                "tools.web_search=false", "memories.use_memories=false",
                "memories.generate_memories=false", "skills.include_instructions=false",
            ):
                command.extend(("--config", setting))
            instruction = (root / "docs" / "traderepublic_operator.md").read_text(encoding="utf-8")
            instruction_path = workdir / "operator-instructions.md"
            _private_text(instruction_path, instruction)
            command.extend(("--config", f"model_instructions_file={json.dumps(str(instruction_path))}"))
            command.append(prompt)
            return command

        server_key = "".join(c if c.isalnum() or c in "_-" else "_" for c in server)
        _private_json(workdir / "opencode.json", {
            "$schema": "https://opencode.ai/config.json",
            "mcp": {"servers": {server: {
                "type": "local", "command": server_command,
                "cwd": str(root), "environment": server_env, "codemode": False,
            }}},
        })
        native_tools = [f"{server_key}_{tool}" for tool in tools]
        permissions = [
            {"action": "*", "resource": "*", "effect": "deny"},
            *({"action": name, "resource": "*", "effect": "allow"} for name in native_tools),
        ]
        instructions = (root / "docs" / "traderepublic_operator.md").read_text(encoding="utf-8")
        agent = (
            "---\n"
            "description: Scheduled Trade Republic operator\n"
            "mode: primary\n"
            f"permissions: {json.dumps(permissions, ensure_ascii=False)}\n"
            "---\n\n"
            + instructions
        )
        _private_text(workdir / ".opencode" / "agents" / "traderepublic_operator.md", agent)
        return [binary, "run", "--format", "json", "--agent", "traderepublic_operator",
                "--model", model, prompt]

    def run(
        self, prompt: str, *, mandate, lease: dict, lease_check,
        deadline_monotonic: float, consume_provider_quota,
        model: str, effort: str = "high",
    ) -> dict[str, Any]:
        if not isinstance(prompt, str) or not prompt.strip() or len(prompt) > 4000:
            raise ValueError("scheduled operator prompt is invalid")
        if not isinstance(model, str) or not model.strip() or len(model) > 160:
            raise ValueError("scheduled operator model is invalid")
        if effort not in {"low", "medium", "high", "max"}:
            raise ValueError("scheduled operator effort is invalid")
        if not lease_check():
            raise OperatorCarrierError("operator session lease is unavailable")
        remaining = float(deadline_monotonic) - time.monotonic()
        if remaining <= 0:
            return {
                "iterations": 0, "triggers": 0, "staged_intents": 0,
                "refusals": 1, "stop_reason": "max_session_minutes",
            }
        binary = shutil.which(self.executable)
        if binary is None:
            raise OperatorCarrierError("operator client executable is unavailable")

        manifest = load_operator_manifest()
        server = manifest["servers"]["live"]
        ranks = {"analyze": 0, "stage": 1, "live_auto_bounded": 2}
        tier = min((self.server_tier, mandate.tier), key=lambda item: ranks[item])
        tools = list(manifest["tiers"][tier])
        root = Path(__file__).resolve().parents[2]
        with tempfile.TemporaryDirectory(prefix="tr-agent-wake-") as temporary:
            workdir = Path(temporary).resolve()
            os.chmod(workdir, 0o700)
            server_env = _server_environment(self.client, tier, lease)
            scheduled_prompt = _scheduled_prompt(mandate, prompt)
            command = self._command(
                binary, root, workdir, server, tools, server_env,
                scheduled_prompt, model, effort,
            )

            def progress(event):
                del event
                if not lease_check() or time.monotonic() >= deadline_monotonic:
                    raise OperatorCarrierError("operator session lease or deadline expired")

            if not lease_check():
                raise OperatorCarrierError("operator session lease is unavailable")
            provider = model.partition("/")[0] if "/" in model else self.client
            consume_provider_quota(provider, 1, self.provider_call_limit)
            if self.client == "claude":
                from tradingagents.evaluation.claude_code_runner import _ClaudeStreamParser

                parser = _ClaudeStreamParser(server_name=server)
                server_name = server
            elif self.client == "codex":
                from tradingagents.evaluation.codex_code_runner import _CodexStreamParser

                parser = _CodexStreamParser(server_name=server)
                # The final argument is already supplied by _command.
                server_name = server
            else:
                from tradingagents.evaluation.opencode_code_runner import _OpenCodeStreamParser

                parser = _OpenCodeStreamParser(server_name=server)
                server_name = server

            if not lease_check():
                raise OperatorCarrierError("operator session lease is unavailable")

            def consume_line(line):
                parser.consume(line)
                progress({"line": True})

            timeout = min(self.timeout_seconds, remaining)
            try:
                outcome = stream_jsonl_process(
                    command,
                    cwd=workdir,
                    env=_client_environment(),
                    timeout_seconds=timeout,
                    on_line=consume_line,
                )
            except JsonlProcessError:
                raise OperatorCarrierError("scheduled client process failed") from None
            if outcome.returncode != 0:
                raise OperatorCarrierError("scheduled client returned a failure status")
            parsed = parser.result()
            if self.client == "claude" and parsed.get("result_is_error"):
                subtype = parsed.get("result_subtype")
                if isinstance(subtype, str) and any(
                    marker in subtype.lower() for marker in ("budget", "quota", "rate_limit")
                ):
                    from tradingagents.execution.schedule import OperatorQuotaExhausted

                    raise OperatorQuotaExhausted("provider_quota_exhausted")
                raise OperatorCarrierError("scheduled client turn failed")
            if not parsed.get("response"):
                raise OperatorCarrierError("scheduled client returned no final response")
            if not lease_check():
                raise OperatorCarrierError("operator session lease is unavailable")

            calls = parsed.get("tool_calls", [])
            if not isinstance(calls, list):
                calls = []
            names = [str(call.get("name", "")) for call in calls if isinstance(call, dict)]
            staged = sum(name.endswith("__tr_request_order") for name in names)
            triggers = sum(name.endswith("__tr_wait_for_trigger") for name in names)
            return {
                "iterations": 1, "triggers": triggers, "staged_intents": staged,
                "refusals": 0, "stop_reason": "session_complete",
                "client": self.client, "server_name": server_name,
                "duration_seconds": outcome.duration_seconds,
            }
