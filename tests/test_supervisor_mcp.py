"""MCP protocol contract: one fixed, argument-free, read-only status tool."""

from __future__ import annotations

import asyncio
import importlib
import json
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

import pytest

from tradingagents.execution.audit import AuditLog
from tradingagents.execution.store import ExecutionStore
from tradingagents.supervisor.memory import attach_memory_context
from tradingagents.supervisor.models import MemoryContextEntry
from tradingagents.supervisor.snapshot import build_snapshot


@pytest.mark.parametrize("entrypoint", ["module", "standalone"])
def test_mcp_exposes_only_fixed_status_tool_with_no_arguments(tmp_path, entrypoint):
    pytest.importorskip("mcp")
    client_session = importlib.import_module("mcp.client.session").ClientSession
    stdio = importlib.import_module("mcp.client.stdio")
    database = tmp_path / "state.db"
    store = ExecutionStore(database)
    AuditLog(store).append("synthetic_event", {})
    store.record_watch_pass("account-key", "paper", "2026-10-07", 1791321000.0, 1.0)
    snapshot_path = tmp_path / "snapshot.json"
    observed_at = datetime.fromtimestamp(1791321000.0, timezone.utc)
    snapshot = build_snapshot(
        database,
        mode="paper",
        now=observed_at,
        max_age_seconds=60,
    )
    assert snapshot.account_ref is not None
    memory = MemoryContextEntry(
        memory_ref="a" * 32,
        kind="pending",
        scope="paper",
        scope_ref=snapshot.account_ref,
        content="Review the watch threshold decision.",
        provenance_ref="operator/session-2026-10-07",
        approved_at=datetime.fromtimestamp(1791320000.0, timezone.utc),
        review_at=datetime.fromtimestamp(1791920000.0, timezone.utc),
        expires_at=datetime.fromtimestamp(1794000000.0, timezone.utc),
    )
    snapshot = attach_memory_context(snapshot, [memory], now=observed_at)
    snapshot_path.write_text(
        snapshot.model_dump_json(),
        encoding="utf-8",
    )
    if entrypoint == "module":
        args = ["-m", "tradingagents.supervisor.mcp_server"]
    else:
        args = [str(Path(__file__).parents[1] / "tradingagents/supervisor/mcp_server.py")]
    server = stdio.StdioServerParameters(
        command=sys.executable,
        args=[*args, "--snapshot", str(snapshot_path)],
        cwd=str(Path(__file__).parents[1]),
    )

    async def exercise_contract():
        async with (
            stdio.stdio_client(server) as (read_stream, write_stream),
            client_session(read_stream, write_stream) as session,
        ):
            await session.initialize()
            listed = await session.list_tools()
            assert [item.name for item in listed.tools] == ["get_tai_status"]
            tool = listed.tools[0]
            assert tool.inputSchema.get("properties", {}) == {}
            assert tool.annotations.readOnlyHint is True
            result = await session.call_tool("get_tai_status", arguments={})
            assert result.isError is not True
            assert result.structuredContent["mode"] == "paper"
            assert result.structuredContent["audit_integrity"] == "valid"
            assert result.structuredContent["memory_context"][0]["advisory_only"] is True

            invalid = await session.call_tool(
                "get_tai_status", arguments={"path": "/tmp/secret.db"}
            )
            assert invalid.isError is True
            assert "/tmp/secret.db" not in " ".join(
                item.text for item in invalid.content if hasattr(item, "text")
            )

    asyncio.run(exercise_contract())


def test_invalid_snapshot_fails_closed_without_echoing_input(tmp_path):
    snapshot_path = tmp_path / "bad.json"
    snapshot_path.write_text(json.dumps({"private": "MCP_ERROR_SECRET_SENTINEL"}), encoding="utf-8")
    result = subprocess.run(
        [
            sys.executable,
            "-m",
            "tradingagents.supervisor.mcp_server",
            "--snapshot",
            str(snapshot_path),
        ],
        cwd=Path(__file__).parents[1],
        input="",
        capture_output=True,
        text=True,
        check=False,
        timeout=10,
    )
    assert result.returncode != 0
    assert "MCP_ERROR_SECRET_SENTINEL" not in result.stdout + result.stderr
