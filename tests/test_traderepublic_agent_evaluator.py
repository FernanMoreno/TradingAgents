import json
from pathlib import Path
from subprocess import CompletedProcess

from tradingagents.evaluation.claude_code_runner import ClaudeCodeRunner
from tradingagents.evaluation.traderepublic_agent_evaluator import (
    read_agent_evaluation,
    run_agent_evaluation,
)
from tradingagents.simulated_traderepublic_service import SimulatedTradeRepublicService

_ISIN = "ZZ0000000008"


def _scenario(tmp_path: Path):
    (tmp_path / "candles.csv").write_text(
        "timestamp,open,high,low,close,volume\n"
        "2026-01-06,10,10.5,9.5,10,1000\n"
        "2026-01-07,11,11.5,10.5,11,1000\n"
        "2026-01-08,12,12.5,11.5,12,1000\n"
        "2026-01-09,13,13.5,12.5,13,1000\n",
        encoding="utf-8",
    )
    scenario = {
        "schema_version": 1,
        "name": "agent-eval-test",
        "currency": "EUR",
        "initial_cash": 1000,
        "instruments": {
            "DEMO": {
                "candles": "candles.csv", "currency": "EUR", "favorite": True,
                "isin": _ISIN, "exchange_id": "LSX", "ticker": "DEMO",
                "name": "Demo Instrument", "asset_type": "stock", "data_symbol": "DEMO",
            }
        },
        "strategy": {"type": "sma_crossover", "fast_window": 1, "slow_window": 2, "quantity": 1},
        "fill_model": {
            "version": 1, "commission_fixed": 1, "commission_bps": 10,
            "spread_bps": 20, "slippage_bps": 5,
            "max_participation_pct": 1, "max_wait_bars": 3,
        },
    }
    path = tmp_path / "scenario.json"
    path.write_text(json.dumps(scenario), encoding="utf-8")
    return path


class OneBuyRunner:
    def __init__(self):
        self.calls = []

    def run(self, prompt, **kwargs):
        self.calls.append(kwargs["as_of"])
        service = SimulatedTradeRepublicService(
            kwargs["scenario_path"], blind=True, as_of=kwargs["as_of"],
            portfolio_state=kwargs["portfolio_state"], defer_fills=True,
            order_log_path=kwargs["order_log_path"],
        )
        account = service.account_snapshot()
        if len(self.calls) == 1:
            assert account["positions"] == []
            order = service.request_order(
                isin=_ISIN, exchange_id="LSX", side="buy", quantity=10,
                order_type="market",
            )
            assert order["state"] == "open"
            tool_calls = [{"name": "mcp__trade_republic__tr_request_order", "input": {}}]
        else:
            assert account["positions"][0]["quantity"] == "10"
            assert float(account["available_cash"]["amount"]) < 900
            tool_calls = []
        return {
            "response": "Tesis con evidencia a favor y en contra; comprar solo dentro del riesgo.",
            "cost_usd": 0.1,
            "cost_reported": True,
            "duration_seconds": 1.0,
            "tool_calls": tool_calls,
        }


class HoldRunner:
    def __init__(self):
        self.calls = []

    def run(self, _prompt, **kwargs):
        self.calls.append(kwargs["as_of"])
        return {"response": "Mantener efectivo.", "cost_usd": 0.01, "cost_reported": True}


def test_agent_evaluation_advances_time_carries_portfolio_and_fills_next_candle(tmp_path):
    runner = OneBuyRunner()
    run_dir = run_agent_evaluation(
        _scenario(tmp_path), runner=runner, output_root=tmp_path / "runs",
        run_id="agent-test", max_steps=4, every_n_bars=1, warmup_bars=0,
        max_budget_usd=1.0,
    )
    report = read_agent_evaluation(run_dir)
    fills = list(csv_rows(run_dir / "fills.csv"))
    trace = json.loads((run_dir / "decision_trace.json").read_text(encoding="utf-8"))

    assert len(runner.calls) == 4
    assert fills[0]["timestamp"].startswith("2026-01-07")
    assert runner.calls[0].startswith("2026-01-06")
    assert report["metrics"]["ending_positions"] == {"DEMO": 10}
    assert report["metrics"]["total_fees"] > 0
    assert report["metrics"]["model_cost_usd"] == 0.4
    assert report["metrics"]["model_cost_complete"] is True
    assert report["baselines"]["cash"]["total_return_pct"] == 0
    assert report["baselines"]["equal_weight_buy_and_hold"]["status"] == "available"
    assert "simulation" not in trace[0]["response"].lower()
    assert report["execution_boundary"]["live_broker_used"] is False


def test_claude_runner_only_configures_the_blind_mcp_and_no_builtin_tools(tmp_path, monkeypatch):
    import tradingagents.evaluation.claude_code_runner as claude_runner

    calls = {}

    def fake_run(command, **kwargs):
        calls["command"] = command
        calls["env"] = kwargs["env"]
        config_index = command.index("--mcp-config") + 1
        calls["config"] = json.loads(Path(command[config_index]).read_text(encoding="utf-8"))
        stream = [
            json.dumps({"type": "assistant", "message": {"content": [{
                "type": "tool_use", "id": "tool-1",
                "name": "mcp__trade_republic__tr_quote", "input": {"isin": _ISIN},
            }]}}),
            json.dumps({"type": "result", "result": "Hold with reasoned evidence.",
                        "total_cost_usd": 0.1}),
        ]
        return CompletedProcess(command, 0, "\n".join(stream), "")

    monkeypatch.setattr(claude_runner.shutil, "which", lambda _name: "/usr/bin/claude")
    monkeypatch.setattr(claude_runner.subprocess, "run", fake_run)
    monkeypatch.setenv("TRADINGAGENTS_TR_SESSION_FILE", "/secret/session.json")
    result = ClaudeCodeRunner().run(
        "Review the account.", scenario_path=tmp_path / "scenario.json",
        as_of="2026-01-07T00:00:00Z", portfolio_state={"cash": "1000"},
        order_log_path=tmp_path / "orders.json", workdir=tmp_path / "step",
        model="sonnet", effort="medium", max_budget_usd=1.0,
    )

    command = calls["command"]
    assert "--strict-mcp-config" in command
    assert command[command.index("--tools") + 1] == ""
    assert command[command.index("--model") + 1] == "sonnet"
    assert command[command.index("--effort") + 1] == "medium"
    assert set(calls["config"]["mcpServers"]) == {"trade_republic"}
    assert "TRADINGAGENTS_TR_SESSION_FILE" not in calls["env"]
    assert result["cost_usd"] == 0.1
    assert result["tool_calls"][0]["name"] == "mcp__trade_republic__tr_quote"


def test_evaluator_waits_for_the_configured_warmup_history(tmp_path):
    runner = HoldRunner()
    run_agent_evaluation(
        _scenario(tmp_path), runner=runner, output_root=tmp_path / "runs",
        run_id="warmup-test", max_steps=1, every_n_bars=1, warmup_bars=2,
        max_budget_usd=0.1,
    )

    assert runner.calls == ["2026-01-08T00:00:00Z"]


def test_agent_evaluation_carries_prior_decisions_into_later_prompts(tmp_path):
    class MemoryRunner:
        def __init__(self):
            self.prompts = []

        def run(self, prompt, **_kwargs):
            self.prompts.append(prompt)
            response = (
                "SAP invalidation: close below 95 EUR; review the thesis at the next step."
                if len(self.prompts) == 1
                else "Re-evaluated the previous SAP invalidation against current candles."
            )
            return {"response": response, "cost_usd": 0.01, "cost_reported": True}

    runner = MemoryRunner()
    run_dir = run_agent_evaluation(
        _scenario(tmp_path), runner=runner, output_root=tmp_path / "runs",
        run_id="decision-memory", max_steps=2, every_n_bars=1, warmup_bars=0,
        max_budget_usd=0.1,
    )

    assert "Historial de decisiones anteriores" not in runner.prompts[0]
    assert "SAP invalidation: close below 95 EUR" in runner.prompts[1]
    assert "Revisión previa 2026-01-06T00:00:00Z" in runner.prompts[1]
    trace = json.loads((run_dir / "decision_trace.json").read_text(encoding="utf-8"))
    assert len(trace[0]["evaluation_prompt_sha256"]) == 64


def csv_rows(path: Path):
    import csv

    with path.open(encoding="utf-8", newline="") as handle:
        yield from csv.DictReader(handle)
