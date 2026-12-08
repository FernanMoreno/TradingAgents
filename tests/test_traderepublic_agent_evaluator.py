import hashlib
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from subprocess import CompletedProcess

import pytest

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
            "provider_model_id": "claude-sonnet-4-5-20250929",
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
    assert report["model"]["exact_revision_available"] is True
    assert report["model"]["exact_revision"] == "claude-sonnet-4-5-20250929"
    assert report["model"]["operator_instructions_sha256"]
    assert report["price_adjustment_basis"][0]["basis"].startswith("local OHLCV")
    assert report["cost_model"]["spread"]["modeled"] is True
    assert report["cost_model"]["market_impact"]["modeled"] is False
    assert report["cost_model"]["dividends_corporate_actions"]["modeled"] is False
    assert report["cost_model"]["currency_conversion"]["modeled"] is False
    assert report["cost_model"]["taxes"]["modeled"] is False


def test_claude_runner_only_configures_the_blind_mcp_and_no_builtin_tools(tmp_path, monkeypatch):
    import tradingagents.evaluation.claude_code_runner as claude_runner

    calls = {}

    def fake_run(command, **kwargs):
        calls["command"] = command
        calls["env"] = kwargs["env"]
        config_index = command.index("--mcp-config") + 1
        calls["config"] = json.loads(Path(command[config_index]).read_text(encoding="utf-8"))
        stream = [
            json.dumps({"type": "system", "subtype": "init", "model": "claude-sonnet-4-5-20250929"}),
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
        order_log_path=tmp_path / "orders.json",
        decision_journal_path=tmp_path / "decision-journal.json", workdir=tmp_path / "step",
        model="sonnet", effort="medium", max_budget_usd=1.0,
    )

    command = calls["command"]
    assert "--strict-mcp-config" in command
    assert command[command.index("--tools") + 1] == ""
    assert command[command.index("--model") + 1] == "sonnet"
    assert command[command.index("--effort") + 1] == "medium"
    mcp_args = calls["config"]["mcpServers"]["trade_republic"]["args"]
    assert str(tmp_path / "decision-journal.json") in mcp_args
    allowed_tools = command[command.index("--allowedTools") + 1:command.index("--strict-mcp-config")]
    assert "mcp__trade_republic__tr_decision_context" in allowed_tools
    assert "mcp__trade_republic__tr_record_decision" in allowed_tools
    assert "mcp__trade_republic__tr_research_bundle" in allowed_tools
    assert "--no-session-persistence" in command
    assert set(calls["config"]["mcpServers"]) == {"trade_republic"}
    assert "TRADINGAGENTS_TR_SESSION_FILE" not in calls["env"]
    assert calls["env"]["CLAUDE_CODE_DISABLE_AUTO_MEMORY"] == "1"
    assert result["cost_usd"] == 0.1
    assert result["tool_calls"][0]["name"] == "mcp__trade_republic__tr_quote"
    assert result["provider_model_id"] == "claude-sonnet-4-5-20250929"


def test_evaluator_waits_for_the_configured_warmup_history(tmp_path):
    runner = HoldRunner()
    run_dir = run_agent_evaluation(
        _scenario(tmp_path), runner=runner, output_root=tmp_path / "runs",
        run_id="warmup-test", max_steps=1, every_n_bars=1, warmup_bars=2,
        max_budget_usd=0.1,
    )

    assert runner.calls == ["2026-01-08T00:00:00Z"]
    model = read_agent_evaluation(run_dir)["model"]
    assert model["provider_model_ids"] == []
    assert model["exact_revision_available"] is False
    assert model["exact_revision"] is None


def test_agent_evaluation_does_not_feed_freeform_prior_responses_to_later_prompts(tmp_path):
    class MemoryRunner:
        def __init__(self):
            self.prompts = []

        def run(self, prompt, **_kwargs):
            self.prompts.append(prompt)
            response = (
                "PRIVATE_RAW_RESPONSE_MARKER: SAP invalidation below 95 EUR."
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

    assert "PRIVATE_RAW_RESPONSE_MARKER" not in runner.prompts[1]
    assert "tr_decision_context" in runner.prompts[1]
    assert "tr_record_decision" in runner.prompts[1]
    trace = json.loads((run_dir / "decision_trace.json").read_text(encoding="utf-8"))
    assert len(trace[0]["evaluation_prompt_sha256"]) == 64


def test_agent_evaluation_keeps_structured_memory_bounded_over_100_steps(tmp_path):
    scenario_path = _scenario(tmp_path)
    candle_lines = ["timestamp,open,high,low,close,volume"]
    for offset in range(105):
        stamp = (datetime(2026, 1, 6, tzinfo=timezone.utc) + timedelta(days=offset)).date()
        close = 10 + offset / 100
        candle_lines.append(f"{stamp.isoformat()},{close},{close + 0.1},{close - 0.1},{close},1000")
    (tmp_path / "candles.csv").write_text("\n".join(candle_lines) + "\n", encoding="utf-8")
    raw_scenario = json.loads(scenario_path.read_text(encoding="utf-8"))
    raw_scenario["decision_context"] = {
        "max_records": 4, "max_serialized_bytes": 1600, "stale_after_days": 3650,
    }
    scenario_path.write_text(json.dumps(raw_scenario), encoding="utf-8")

    class JournalRunner:
        def __init__(self):
            self.prompt_lengths = []
            self.context_counts = []
            self.context_budgets = []

        def run(self, prompt, **kwargs):
            self.prompt_lengths.append(len(prompt))
            service = SimulatedTradeRepublicService(
                kwargs["scenario_path"],
                blind=True,
                as_of=kwargs["as_of"],
                portfolio_state=kwargs["portfolio_state"],
                decision_journal_path=kwargs["decision_journal_path"],
            )
            context = service.decision_context([_ISIN])
            self.context_counts.append(len(context["prior_records"]))
            self.context_budgets.append(context["context_budget"]["serialized_bytes"])
            assert all(item["as_of"] <= kwargs["as_of"] for item in context["prior_records"])
            sequence = len(self.prompt_lengths)
            service.record_decision({
                "decision_id": f"decision-{sequence:03d}",
                "instruments": [{"isin": _ISIN, "exchange_id": "LSX"}],
                "action": "hold",
                "thesis_summary": "Hold while the dated evidence and invalidation condition remain unchanged.",
                "invalidation_conditions": ["Close below the observed support level."],
                "evidence_refs": [],
                "order_refs": [],
            })
            return {
                "response": f"PRIVATE_RESPONSE_{sequence}",
                "cost_usd": 0.001,
                "cost_reported": True,
            }

    runner = JournalRunner()
    run_agent_evaluation(
        scenario_path,
        runner=runner,
        output_root=tmp_path / "runs",
        run_id="one-hundred-decisions",
        max_steps=100,
        every_n_bars=1,
        warmup_bars=0,
        max_budget_usd=1.0,
    )

    assert len(runner.prompt_lengths) == 100
    assert 0 < runner.context_counts[-1] <= 4
    assert max(runner.context_budgets) <= 1600
    assert max(runner.prompt_lengths) - min(runner.prompt_lengths) <= 4


@pytest.mark.parametrize(
    ("interval", "expected_periods"),
    [("1d", 252.0), ("5m", 252.0 * 78), ("1wk", 52.0)],
)
def test_agent_evaluation_annualizes_risk_metrics_from_data_provenance(
    tmp_path, interval, expected_periods
):
    scenario_path = _scenario(tmp_path)
    scenario = json.loads(scenario_path.read_text(encoding="utf-8"))
    scenario["initial_positions"] = {"DEMO": 1}
    scenario["initial_prices"] = {"DEMO": 10}
    scenario_path.write_text(json.dumps(scenario), encoding="utf-8")
    candle_path = tmp_path / "candles.csv"
    first = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = ["timestamp,open,high,low,close,volume"]
    for index in range(24):
        timestamp = first + timedelta(days=index)
        close = 10 + index + (index % 3)
        rows.append(f"{timestamp.date().isoformat()},{close},{close + 1},{close - 1},{close},1000")
    candle_path.write_text("\n".join(rows) + "\n", encoding="utf-8")
    candle_hash = hashlib.sha256(candle_path.read_bytes()).hexdigest()
    candle_path.with_suffix(".metadata.json").write_text(
        json.dumps({"provider": "fixture", "interval": interval, "currency": "EUR",
                    "sha256": candle_hash}),
        encoding="utf-8",
    )
    runner = HoldRunner()

    run_dir = run_agent_evaluation(
        scenario_path, runner=runner, output_root=tmp_path / "runs",
        run_id=f"interval-aware-{interval}", max_steps=1, every_n_bars=1, warmup_bars=0,
        max_budget_usd=0.1,
    )
    report = read_agent_evaluation(run_dir)

    assert report["metrics"]["annualized_volatility_pct"] is not None
    assert report["metrics"]["sharpe_ratio"] is not None
    assert report["metrics"]["periods_per_year"] == expected_periods
    assert f"{interval} equity bars" in report["metrics"]["annualization_convention"]


def test_agent_evaluation_withholds_annualization_for_missing_metadata_and_short_history(tmp_path):
    run_dir = run_agent_evaluation(
        _scenario(tmp_path), runner=HoldRunner(), output_root=tmp_path / "runs",
        run_id="unknown-frequency", max_steps=1, every_n_bars=1, warmup_bars=0,
        max_budget_usd=0.1,
    )
    metrics = read_agent_evaluation(run_dir)["metrics"]

    assert metrics["periods_per_year"] is None
    assert metrics["annualized_volatility_pct"] is None
    assert "missing interval metadata" in metrics["risk_metrics_note"]
    assert "fewer than 20" in metrics["risk_metrics_note"]


def test_agent_evaluation_withholds_annualization_for_mixed_intervals(tmp_path):
    scenario_path = _scenario(tmp_path)
    config = json.loads(scenario_path.read_text(encoding="utf-8"))
    first = datetime(2026, 1, 1, tzinfo=timezone.utc)
    rows = ["timestamp,open,high,low,close,volume"]
    for index in range(24):
        timestamp = first + timedelta(days=index)
        close = 10 + index + (index % 3)
        rows.append(f"{timestamp.date().isoformat()},{close},{close + 1},{close - 1},{close},1000")
    csv_contents = "\n".join(rows) + "\n"
    for filename, interval in (("candles.csv", "5m"), ("other.csv", "1d")):
        candle_path = tmp_path / filename
        candle_path.write_text(csv_contents, encoding="utf-8")
        candle_hash = hashlib.sha256(candle_path.read_bytes()).hexdigest()
        candle_path.with_suffix(".metadata.json").write_text(
            json.dumps({"provider": "fixture", "interval": interval, "currency": "EUR",
                        "sha256": candle_hash}),
            encoding="utf-8",
        )
    config["instruments"]["OTHER"] = {
        **config["instruments"]["DEMO"], "candles": "other.csv", "favorite": False,
        "isin": "ZZ0000000009", "ticker": "OTHER", "name": "Other Instrument",
        "data_symbol": "OTHER",
    }
    config["initial_positions"] = {"DEMO": 1}
    config["initial_prices"] = {"DEMO": 10}
    scenario_path.write_text(json.dumps(config), encoding="utf-8")

    run_dir = run_agent_evaluation(
        scenario_path, runner=HoldRunner(), output_root=tmp_path / "runs",
        run_id="mixed-frequency", max_steps=1, every_n_bars=1, warmup_bars=0,
        max_budget_usd=0.1,
    )
    metrics = read_agent_evaluation(run_dir)["metrics"]

    assert metrics["periods_per_year"] is None
    assert metrics["annualized_volatility_pct"] is None
    assert "mixed intervals" in metrics["risk_metrics_note"]


def csv_rows(path: Path):
    import csv

    with path.open(encoding="utf-8", newline="") as handle:
        yield from csv.DictReader(handle)
