"""Read-only validation of project MCP registrations and operator permissions."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

import tomllib
import typer

_CLIENTS = {
    "claude_code": {
        "registration": ".mcp.json", "profile": ".claude/agents/traderepublic_operator.md",
        "global": "~/.claude.json", "module": "tradingagents.traderepublic_mcp_server",
    },
    "codex": {
        "registration": ".codex/config.toml", "profile": ".codex/agents/traderepublic_operator.toml",
        "global": "~/.codex/config.toml", "module": "tradingagents.traderepublic_mcp_server",
    },
    "opencode": {
        "registration": "opencode.json", "profile": ".opencode/agents/traderepublic_operator.md",
        "global": "~/.config/opencode/opencode.json", "module": "tradingagents.traderepublic_mcp_server",
    },
}
_ALIASES = {"trade_republic", "tradingagents-traderepublic-simulation", "tradingagents-traderepublic-shadow"}


def _read_config(path: Path) -> dict[str, Any]:
    raw = path.read_bytes()
    if path.suffix == ".toml":
        return tomllib.loads(raw.decode("utf-8"))
    return json.loads(raw)


def _registration(client: str, root: Path) -> tuple[dict[str, Any], dict[str, Any]]:
    config = _read_config(root / _CLIENTS[client]["registration"])
    if client == "claude_code":
        servers = config.get("mcpServers", {})
        return config, servers
    if client == "codex":
        servers = config.get("mcp_servers", {})
        return config, servers
    servers = (config.get("mcp") or {}).get("servers", {})
    return config, servers


def _frontmatter(path: Path) -> tuple[dict[str, Any], str]:
    text = path.read_text(encoding="utf-8")
    if not text.startswith("---\n"):
        raise ValueError("operator profile has no frontmatter")
    _, header, body = text.split("---", 2)
    import yaml

    metadata = yaml.safe_load(header) or {}
    if not isinstance(metadata, dict):
        raise ValueError("operator profile frontmatter is invalid")
    return metadata, body.strip()


def _command_and_args(client: str, registration: dict[str, Any]) -> list[str]:
    command = registration.get("command")
    args = registration.get("args", [])
    if client == "opencode":
        if not isinstance(command, list):
            raise ValueError("OpenCode command must be an argument list")
        return command
    if not isinstance(command, str) or not isinstance(args, list):
        raise ValueError("MCP command or arguments are malformed")
    return [command, *args]


def _expected_tools(
    client: str, profile_path: Path, tier_tools: list[str], server: str,
    registration: dict[str, Any],
) -> set[str]:
    if client == "codex":
        return set(registration.get("enabled_tools", []))
    metadata, _body = _frontmatter(profile_path)
    if client == "claude_code":
        prefix = f"mcp__{server}__"
        return {
            item.removeprefix(prefix) for item in metadata.get("tools", [])
            if isinstance(item, str) and item.startswith(prefix)
        }
    prefix = "".join(character if character.isalnum() or character in "_-" else "_" for character in server)
    allowed = set()
    for rule in metadata.get("permissions", []):
        if isinstance(rule, dict) and rule.get("effect") == "allow":
            action = rule.get("action")
            prefix_action = prefix + "_"
            if isinstance(action, str) and action.startswith(prefix_action):
                allowed.add(action.removeprefix(prefix_action))
    return allowed


def _registration_signature(client: str, registration: dict[str, Any]) -> tuple[str | None, str | None]:
    try:
        command = _command_and_args(client, registration)
    except Exception:
        return None, None
    module = next((item for item in command if item.startswith("tradingagents.traderepublic_")), None)
    return command[0] if command else None, module


def _find_global_servers(value: Any, names: set[str]) -> list[tuple[str, dict[str, Any]]]:
    found = []
    if isinstance(value, dict):
        for key, item in value.items():
            if key in names and isinstance(item, dict):
                found.append((key, item))
            found.extend(_find_global_servers(item, names))
    elif isinstance(value, list):
        for item in value:
            found.extend(_find_global_servers(item, names))
    return found


def _default_global_paths() -> dict[str, Path]:
    home = Path.home()
    return {
        "claude_code": home / ".claude.json",
        "codex": home / ".codex" / "config.toml",
        "opencode": home / ".config" / "opencode" / "opencode.json",
    }


def _session_present() -> bool:
    kind = os.environ.get("TRADINGAGENTS_TR_SESSION_STORE", "keyring").strip().lower()
    phone = os.environ.get("TRADINGAGENTS_TR_PHONE", "").strip()
    try:
        from tradingagents.execution.broker.traderepublic.client import default_session_store

        if kind == "file" and not os.environ.get("TRADINGAGENTS_TR_SESSION_FILE", "").strip():
            return False
        if kind == "keyring" and not phone:
            return False
        return default_session_store().load(phone) is not None
    except Exception:
        return False


def inspect_clients(
    root: str | Path,
    *,
    global_configs: dict[str, str | Path | None] | None = None,
    session_probe=None,
) -> list[dict[str, Any]]:
    """Check repo registrations, client profiles, global drift, and session presence."""
    root = Path(root).expanduser().resolve()
    code_root = Path(__file__).resolve().parents[1]
    manifest_path = code_root / "tradingagents" / "resources" / "tr-operator-manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    expected_server = manifest["servers"]["live"]
    global_paths = _default_global_paths() if global_configs is None else {
        name: Path(path).expanduser().resolve() if path is not None else None
        for name, path in global_configs.items()
    }
    has_session = (session_probe or _session_present)()
    results = []
    for client, paths in _CLIENTS.items():
        mismatches: list[str] = []
        try:
            config, servers = _registration(client, root)
            registration = servers.get(expected_server)
            if not isinstance(registration, dict):
                mismatches.append(f"project registration missing {expected_server}")
                registration = {}
            if any(name in servers for name in _ALIASES):
                mismatches.append("project registration contains a simulation or shadow alias")
            env = registration.get("env") or registration.get("environment") or {}
            if not isinstance(env, dict):
                mismatches.append("project registration environment is malformed")
                env = {}
            tier = env.get("TRADINGAGENTS_MCP_TIER")
            if tier not in manifest["tiers"]:
                mismatches.append("project registration tier is missing or unsupported")
                tier = "stage"
            if env.get("TRADINGAGENTS_MCP_CLIENT") != client:
                mismatches.append("project registration client identity does not match")
            command = _command_and_args(client, registration)
            module = paths["module"]
            if not command or command[0] != "uv":
                mismatches.append("MCP executable is not the repo-managed uv launcher")
            if module not in command or any(
                    candidate in command for candidate in {
                        "tradingagents.traderepublic_sim_mcp_server",
                        "tradingagents.traderepublic_shadow_mcp_server",
                    }):
                mismatches.append("MCP entry point is not the live server")
            try:
                project_index = command.index("--project")
                project_value = command[project_index + 1]
                if (root / project_value).resolve() != code_root:
                    mismatches.append("MCP project path does not resolve to this source checkout")
            except (ValueError, IndexError):
                mismatches.append("MCP project path is not pinned to a checkout")
            if client == "opencode":
                cwd = registration.get("cwd")
                if not isinstance(cwd, str) or (root / cwd).resolve() != code_root:
                    mismatches.append("OpenCode working directory does not resolve to this checkout")

            profile_path = root / paths["profile"]
            actual_tools = _expected_tools(
                client, profile_path, manifest["tiers"][tier], expected_server, registration,
            )
            expected_tools = set(manifest["tiers"][tier])
            if actual_tools != expected_tools:
                mismatches.append("operator tool permissions differ from the tier manifest")
            canonical_prompt = (code_root / "docs" / "traderepublic_operator.md").read_text(
                encoding="utf-8",
            ).strip()
            if client == "codex":
                profile = tomllib.loads(profile_path.read_text(encoding="utf-8"))
                profile_prompt = profile.get("developer_instructions", "").strip()
            else:
                _metadata, profile_prompt = _frontmatter(profile_path)
            if " ".join(canonical_prompt.split()) not in " ".join(profile_prompt.split()):
                mismatches.append("operator instructions differ from the canonical source")
            if not has_session:
                mismatches.append("Trade Republic session is not available (presence only)")

            global_path = global_paths.get(client)
            if global_path is not None and global_path.is_file():
                global_config = _read_config(global_path)
                global_servers = _find_global_servers(global_config, _ALIASES)
                if global_servers:
                    mismatches.append("global config contains a simulation or shadow alias")
                live_entries = _find_global_servers(global_config, {expected_server})
                for _name, global_entry in live_entries:
                    global_command, global_module = _registration_signature(client, global_entry)
                    if global_command != "uv" or global_module != module:
                        mismatches.append("global registration points outside the checked-out live server")
                        break
        except FileNotFoundError as exc:
            missing = Path(exc.filename).name if exc.filename else "required file"
            mismatches.append(f"required project file is missing: {missing}")
            tier = None
        except Exception as exc:
            mismatches.append(f"configuration cannot be verified ({type(exc).__name__})")
            tier = None
        results.append({
            "client": client,
            "status": "ok" if not mismatches else "mismatch",
            "tier": tier,
            "session_present": bool(has_session),
            "mismatches": mismatches,
        })
    return results


def run_doctor(root: str | Path, *, global_configs=None, session_probe=None) -> int:
    results = inspect_clients(root, global_configs=global_configs, session_probe=session_probe)
    for result in results:
        label = "PASS" if result["status"] == "ok" else "FAIL"
        typer.echo(f"{label} {result['client']} tier={result['tier'] or 'unknown'} session_present={str(result['session_present']).lower()}")
        for mismatch in result["mismatches"]:
            typer.echo(f"  {mismatch}")
    return 0 if all(item["status"] == "ok" for item in results) else 1


def register_command(app: typer.Typer) -> None:
    @app.command("doctor")
    def doctor(
        root: Path = typer.Option(Path("."), "--root", help="Project checkout to inspect."),  # noqa: B008
    ) -> None:
        """Check effective Trade Republic MCP registrations without printing credentials."""
        raise typer.Exit(code=run_doctor(root))


def main() -> None:
    app = typer.Typer()
    register_command(app)
    app()


if __name__ == "__main__":
    main()
