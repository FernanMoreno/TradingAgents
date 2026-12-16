#!/usr/bin/env python3
"""Render client operator profiles and project MCP registrations from the manifest."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

import tomllib

CODE_ROOT = Path(__file__).resolve().parents[1]
MANIFEST_PATH = CODE_ROOT / "tradingagents" / "resources" / "tr-operator-manifest.json"
INSTRUCTIONS_PATH = CODE_ROOT / "docs" / "traderepublic_operator.md"


def render(root: Path, tier: str) -> None:
    manifest = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    if tier not in manifest["tiers"]:
        raise ValueError(f"unknown tier: {tier}")
    instructions = INSTRUCTIONS_PATH.read_text(encoding="utf-8").strip()
    server = manifest["servers"]["live"]
    tools = manifest["tiers"][tier]
    native_tools = [f"mcp__{server}__{name}" for name in tools]
    opencode_server = "".join(
        character if character.isalnum() or character in "_-" else "_"
        for character in server
    )
    opencode_tools = [f"{opencode_server}_{name}" for name in tools]
    description = (
        "Analyzes Trade Republic evidence and requests actions only within the configured server tier."
    )

    claude = [
        "---", "name: traderepublic_operator", f"description: {description}",
        "model: inherit", "effort: high", "mcpServers:", f"  - {server}", "tools:",
        *(f"  - {name}" for name in native_tools), "---", "", instructions, "",
    ]
    codex = [
        'name = "traderepublic_operator"', f'description = {json.dumps(description, ensure_ascii=False)}',
        'model_reasoning_effort = "high"',
        f"developer_instructions = {json.dumps(instructions, ensure_ascii=False)}",
    ]
    opencode = [
        "---", f"description: {description}", "mode: primary", "permissions:",
        '  - action: "*"', '    resource: "*"', "    effect: deny",
        *(line for name in opencode_tools for line in (
            f"  - action: {name}", '    resource: "*"', "    effect: allow",
        )),
        "---", "", instructions, "",
    ]

    outputs = {
        ".claude/agents/traderepublic_operator.md": "\n".join(claude),
        ".codex/agents/traderepublic_operator.toml": "\n".join(codex) + "\n",
        ".opencode/agents/traderepublic_operator.md": "\n".join(opencode),
    }
    for relative, content in outputs.items():
        path = root / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")

    project_path = "." if root.resolve() == CODE_ROOT.resolve() else str(
        Path(__import__("os").path.relpath(CODE_ROOT, root)).as_posix()
    )
    args = [
        "run", "--project", project_path, "--locked", "python", "-m",
        "tradingagents.mcp_launcher", "tradingagents.traderepublic_mcp_server",
    ]
    env = {
        "TRADINGAGENTS_MCP_TIER": tier,
        "TRADINGAGENTS_TR_SESSION_STORE": "keyring",
        "TRADINGAGENTS_MCP_CLIENT": "claude_code",
    }
    (root / ".mcp.json").write_text(json.dumps({
        "mcpServers": {server: {"command": "uv", "args": args, "env": env}},
    }, indent=2) + "\n", encoding="utf-8")

    codex_config = root / ".codex" / "config.toml"
    codex_config.parent.mkdir(parents=True, exist_ok=True)
    codex_config.write_text(
        f"[mcp_servers.{server}]\n"
        f"command = \"uv\"\nargs = {json.dumps(args)}\n"
        f"env = {{ TRADINGAGENTS_MCP_TIER = {json.dumps(tier)}, "
        f"TRADINGAGENTS_TR_SESSION_STORE = \"keyring\", "
        f"TRADINGAGENTS_MCP_CLIENT = \"codex\" }}\n"
        f"enabled_tools = {json.dumps(tools)}\nrequired = true\n",
        encoding="utf-8",
    )
    with codex_config.open("rb") as stream:
        tomllib.load(stream)

    opencode_config = {
        "$schema": "https://opencode.ai/config.json",
        "mcp": {
            "servers": {
                server: {
                    "type": "local",
                    "command": ["uv", *args],
                    "cwd": project_path,
                    "environment": {**env, "TRADINGAGENTS_MCP_CLIENT": "opencode"},
                    "codemode": False,
                }
            }
        }
    }
    (root / "opencode.json").write_text(
        json.dumps(opencode_config, indent=2) + "\n", encoding="utf-8"
    )


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", type=Path, default=CODE_ROOT)
    parser.add_argument("--tier", choices=("analyze", "stage", "live_auto_bounded"), default="stage")
    args = parser.parse_args()
    render(args.root.expanduser().resolve(), args.tier)


if __name__ == "__main__":
    main()
