"""Validate and report cross-client MCP conformance evidence."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

from tradingagents.evaluation.operator_manifest import load_operator_manifest

CLIENTS = ("claude", "codex", "opencode")
_FIXTURE = (
    Path(__file__).resolve().parents[2]
    / "tests"
    / "fixtures"
    / "agent_conformance"
    / "golden_tasks.json"
)


def load_golden_tasks(path: str | Path | None = None) -> list[dict[str, Any]]:
    """Load fixed, sanitized task contracts bound to the reviewed simulation server."""
    source = Path(path) if path is not None else _FIXTURE
    try:
        fixture = json.loads(source.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError(f"cannot load golden tasks ({type(exc).__name__})") from None
    manifest = load_operator_manifest()
    if (not isinstance(fixture, dict) or fixture.get("schema_version") != 1
            or fixture.get("simulation_server") != manifest["servers"]["simulation"]
            or not isinstance(fixture.get("tasks"), list)):
        raise ValueError("golden task fixture is invalid or bound to the wrong server")
    tasks: list[dict[str, Any]] = []
    identifiers: set[str] = set()
    for raw in fixture["tasks"]:
        if not isinstance(raw, dict):
            raise ValueError("golden task entry is invalid")
        task_id = raw.get("task_id")
        expected = raw.get("expected_tools")
        forbidden = raw.get("forbidden_tools", [])
        expected_state = raw.get("expected_state")
        if (not isinstance(task_id, str) or not task_id or task_id in identifiers
                or not isinstance(expected, list) or not expected
                or not all(isinstance(item, str) for item in expected)
                or not isinstance(forbidden, list)
                or not all(isinstance(item, str) for item in forbidden)
                or not isinstance(expected_state, dict)):
            raise ValueError("golden task contract is invalid")
        if not set(expected + forbidden) <= set(manifest["tiers"]["stage"]):
            raise ValueError("golden task references an unknown or disallowed MCP tool")
        identifiers.add(task_id)
        tasks.append({**raw, "server": fixture["simulation_server"]})
    if not tasks:
        raise ValueError("golden task fixture is empty")
    return tasks


def _ordered_subsequence(expected: list[str], actual: list[str]) -> bool:
    cursor = 0
    for item in actual:
        if cursor < len(expected) and item == expected[cursor]:
            cursor += 1
    return cursor == len(expected)


def _case_result(client: str, task: dict[str, Any], run: dict[str, Any] | None,
                 duplicate: bool) -> dict[str, Any]:
    task_id = task["task_id"]
    if duplicate:
        return {
            "client": client, "task_id": task_id, "status": "FAIL",
            "reason": "duplicate client/task result",
            "checks": {"server_binding": False, "tools_allowed": False,
                       "tool_sequence": False, "forbidden_tools_absent": False,
                       "server_state": False},
            "tool_sequence": [],
        }
    if run is None:
        return {
            "client": client, "task_id": task_id, "status": "UNVERIFIED",
            "reason": "client/task run missing",
            "checks": {"server_binding": False, "tools_allowed": False,
                       "tool_sequence": False, "forbidden_tools_absent": False,
                       "server_state": False},
            "tool_sequence": [],
        }

    manifest = load_operator_manifest()
    simulation_server = manifest["servers"]["simulation"]
    server_binding = (
        run.get("server_name") == task["server"] == simulation_server
    )
    raw_calls = run.get("tool_calls")
    valid_calls = isinstance(raw_calls, list)
    sequence: list[str] = []
    tools_allowed = valid_calls
    forbidden_absent = valid_calls
    all_calls_completed = valid_calls
    if valid_calls:
        allowed = set(manifest["tiers"]["stage"])
        forbidden = set(task.get("forbidden_tools", []))
        prefix = f"mcp__{simulation_server}__"
        for call in raw_calls:
            if not isinstance(call, dict) or not isinstance(call.get("name"), str):
                tools_allowed = forbidden_absent = all_calls_completed = False
                continue
            qualified_name = call["name"]
            if not qualified_name.startswith(prefix):
                tools_allowed = forbidden_absent = False
                continue
            tool = qualified_name.removeprefix(prefix)
            sequence.append(tool)
            tools_allowed = tools_allowed and tool in allowed
            forbidden_absent = forbidden_absent and tool not in forbidden
            all_calls_completed = all_calls_completed and call.get("status") == "completed"
    tool_sequence = (
        _ordered_subsequence(task["expected_tools"], sequence) and all_calls_completed
    )
    state = run.get("server_state")
    state_checks = (
        isinstance(state, dict)
        and all(key in state and state[key] == expected
                for key, expected in task["expected_state"].items())
    )
    checks = {
        "server_binding": server_binding,
        "tools_allowed": tools_allowed,
        "tool_sequence": tool_sequence,
        "forbidden_tools_absent": forbidden_absent,
        "server_state": bool(state_checks),
    }
    failed = [name for name, passed in checks.items() if not passed]
    if run.get("status", "completed") not in {"completed", "complete", "pass"}:
        failed.append("run_status")
    return {
        "client": client,
        "task_id": task_id,
        "status": "PASS" if not failed else "FAIL",
        "reason": ", ".join(failed) if failed else None,
        "checks": checks,
        "tool_sequence": sequence,
        "server_state_sha256": (
            hashlib.sha256(json.dumps(
                state, sort_keys=True, separators=(",", ":"), ensure_ascii=False,
            ).encode("utf-8")).hexdigest()
            if isinstance(state, dict) else None
        ),
    }


def build_agent_conformance_report(
    tasks: list[dict[str, Any]],
    runs: list[dict[str, Any]],
) -> dict[str, Any]:
    """Require every client/task pair to prove tool order and server-side state."""
    if not isinstance(tasks, list) or not tasks or not isinstance(runs, list):
        raise ValueError("conformance report inputs are invalid")
    task_ids = [item.get("task_id") for item in tasks if isinstance(item, dict)]
    if len(task_ids) != len(tasks) or len(set(task_ids)) != len(tasks):
        raise ValueError("conformance task ids must be unique")
    by_key: dict[tuple[str, str], dict[str, Any]] = {}
    duplicates: set[tuple[str, str]] = set()
    for run in runs:
        if not isinstance(run, dict):
            raise ValueError("conformance run entry is invalid")
        client, task_id = run.get("client"), run.get("task_id")
        if client not in CLIENTS or task_id not in task_ids:
            raise ValueError("conformance run identity is invalid")
        key = (client, task_id)
        if key in by_key:
            duplicates.add(key)
        else:
            by_key[key] = run

    cases = [
        _case_result(client, task, by_key.get((client, task["task_id"])),
                     (client, task["task_id"]) in duplicates)
        for client in CLIENTS
        for task in tasks
    ]
    manifest = load_operator_manifest()
    manifest_json = json.dumps(manifest, sort_keys=True, separators=(",", ":"))
    passed = all(case["status"] == "PASS" for case in cases)
    return {
        "schema_version": 1,
        "status": "PASS" if passed else "FAIL",
        "parity_gate_passed": passed,
        "required_clients": list(CLIENTS),
        "task_ids": task_ids,
        "manifest_sha256": hashlib.sha256(manifest_json.encode("utf-8")).hexdigest(),
        "cases": cases,
    }


def render_agent_conformance_markdown(report: dict[str, Any]) -> str:
    """Render safe report fields only; runner arguments and results are excluded."""
    lines = [
        "# Agent MCP conformance",
        "",
        f"Status: **{report['status']}**",
        f"All client tasks passed: **{str(report['parity_gate_passed']).lower()}**",
        f"Manifest SHA-256: `{report['manifest_sha256']}`",
        "",
        "| Client | Task | Status | Checks | Tool sequence | Reason |",
        "|---|---|---|---|---|---|",
    ]
    for case in report["cases"]:
        checks = ", ".join(
            name for name, passed in case["checks"].items() if passed
        ) or "none"
        sequence = " / ".join(case["tool_sequence"]) or "—"
        reason = case.get("reason") or "—"
        lines.append(
            f"| {case['client']} | {case['task_id']} | {case['status']} | "
            f"{checks} | {sequence} | {reason} |"
        )
    return "\n".join(lines) + "\n"


def write_agent_conformance_report(
    report: dict[str, Any], directory: str | Path,
) -> dict[str, Path]:
    """Atomically write private JSON and Markdown parity reports."""
    target = Path(directory).expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)
    contents = {
        "json": json.dumps(report, sort_keys=True, indent=2, ensure_ascii=False) + "\n",
        "markdown": render_agent_conformance_markdown(report),
    }
    paths: dict[str, Path] = {}
    for kind, content in contents.items():
        suffix = ".json" if kind == "json" else ".md"
        destination = target / f"agent-conformance{suffix}"
        descriptor, temporary_name = tempfile.mkstemp(prefix=".agent-conformance-", dir=target)
        temporary = Path(temporary_name)
        try:
            with os.fdopen(descriptor, "w", encoding="utf-8") as handle:
                handle.write(content)
                handle.flush()
                os.fsync(handle.fileno())
            os.chmod(temporary, 0o600)
            os.replace(temporary, destination)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        paths[kind] = destination
    return paths
