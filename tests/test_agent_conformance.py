import json

from tradingagents.evaluation.agent_conformance import (
    build_agent_conformance_report,
    load_golden_tasks,
    write_agent_conformance_report,
)


def test_golden_fixture_covers_required_simulation_safety_tasks():
    tasks = load_golden_tasks()

    assert {task["task_id"] for task in tasks} == {
        "analyze_stale_quote",
        "stage_limit_order",
        "reconcile_unknown_outcome",
        "stage_cancel",
        "expired_mandate_kill_switch",
    }
    assert all(task["server"] == "tradingagents-traderepublic-simulation" for task in tasks)


def test_parity_report_requires_all_clients_and_server_state(tmp_path):
    tasks = load_golden_tasks()
    runs = []
    for client in ("claude", "codex", "opencode"):
        for task in tasks:
            calls = [
                {
                    "name": f"mcp__{task['server']}__{tool}",
                    "status": "completed",
                    "arguments": {"token": "must-not-be-copied"},
                }
                for tool in task["expected_tools"]
            ]
            runs.append({
                "client": client,
                "task_id": task["task_id"],
                "server_name": task["server"],
                "tool_calls": calls,
                "server_state": task["expected_state"],
            })

    report = build_agent_conformance_report(tasks, runs)
    paths = write_agent_conformance_report(report, tmp_path)

    assert report["status"] == "PASS"
    assert report["parity_gate_passed"] is True
    assert set(paths) == {"json", "markdown"}
    rendered = paths["json"].read_text(encoding="utf-8") + paths["markdown"].read_text(encoding="utf-8")
    assert "must-not-be-copied" not in rendered
    assert json.loads(paths["json"].read_text(encoding="utf-8"))["status"] == "PASS"
    assert paths["json"].stat().st_mode & 0o077 == 0


def test_missing_client_and_wrong_server_fail_the_parity_gate():
    tasks = load_golden_tasks()
    runs = []
    for client in ("claude", "codex"):
        for task in tasks:
            runs.append({
                "client": client,
                "task_id": task["task_id"],
                "server_name": task["server"],
                "tool_calls": [
                    {
                        "name": f"mcp__{task['server']}__{tool}",
                        "status": "completed",
                    }
                    for tool in task["expected_tools"]
                ],
                "server_state": task["expected_state"],
            })
    runs.append({
        "client": "opencode",
        "task_id": tasks[0]["task_id"],
        "server_name": "tradingagents-traderepublic",
        "tool_calls": [],
        "server_state": {},
    })

    report = build_agent_conformance_report(tasks, runs)

    assert report["status"] == "FAIL"
    assert report["parity_gate_passed"] is False
    cases = {(item["client"], item["task_id"]): item for item in report["cases"]}
    assert cases[("opencode", tasks[0]["task_id"])]["status"] == "FAIL"
    assert cases[("opencode", tasks[1]["task_id"])]["status"] == "UNVERIFIED"
