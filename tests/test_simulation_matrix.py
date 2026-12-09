"""Scenario-matrix validation and isolation contracts for blind agent evaluations."""

from __future__ import annotations

import hashlib
import json
from datetime import date, timedelta
from pathlib import Path

import pytest

from tradingagents.simulation import SimulationError


def _write_scenario(
    root: Path,
    name: str,
    *,
    symbol: str,
    currency: str = "EUR",
    interval: str = "1d",
    price_basis: str = "adjusted close",
) -> Path:
    scenario_dir = root / "scenarios" / name
    scenario_dir.mkdir(parents=True, exist_ok=True)
    candles = scenario_dir / "candles.csv"
    first = date(2026, 1, 5)
    rows = ["timestamp,open,high,low,close,volume"]
    for index in range(8):
        close = 10 + index + index % 2
        rows.append(
            f"{first + timedelta(days=index)},{close},{close + 1},{close - 1},{close},1000"
        )
    candles.write_text("\n".join(rows) + "\n", encoding="utf-8")
    digest = hashlib.sha256(candles.read_bytes()).hexdigest()
    candles.with_suffix(".metadata.json").write_text(
        json.dumps({
            "provider": "matrix-fixture",
            "currency": currency,
            "interval": interval,
            "price_basis": price_basis,
            "sha256": digest,
        }),
        encoding="utf-8",
    )
    scenario = {
        "schema_version": 1,
        "name": name,
        "currency": currency,
        "initial_cash": 1000,
        "instruments": {
            symbol: {
                "candles": "candles.csv",
                "currency": currency,
                "favorite": True,
                "isin": f"ZZ00000000{len(name):02d}",
                "exchange_id": "LSX",
                "ticker": symbol,
                "name": f"{name} instrument",
                "asset_type": "stock",
                "data_symbol": symbol,
            }
        },
        "strategy": {"type": "sma_crossover", "fast_window": 1, "slow_window": 2, "quantity": 1},
        "fill_model": {
            "version": 1,
            "commission_fixed": 1,
            "commission_bps": 10,
            "spread_bps": 20,
            "slippage_bps": 5,
            "max_participation_pct": 1,
            "max_wait_bars": 3,
        },
    }
    path = scenario_dir / "scenario.json"
    path.write_text(json.dumps(scenario), encoding="utf-8")
    return path


def _manifest(
    root: Path,
    scenarios: list[Path],
    *,
    roles: list[str] | None = None,
    total_budget_usd: float = 1.0,
    run_ids: list[str] | None = None,
    min_turn_budget_usd: float = 0.25,
) -> Path:
    selected_roles = roles or ["development"] * (len(scenarios) - 1) + ["holdout"]
    selected_ids = run_ids or [f"run-{index + 1}" for index in range(len(scenarios))]
    manifest = {
        "schema_version": 1,
        "matrix_id": "matrix-test",
        "total_budget_usd": total_budget_usd,
        "agent": {
            "model": "sonnet",
            "effort": "medium",
            "max_steps": 1,
            "every_n_bars": 1,
            "warmup_bars": 0,
            "min_turn_budget_usd": min_turn_budget_usd,
        },
        "runs": [
            {
                "run_id": run_id,
                "scenario": path.relative_to(root).as_posix(),
                "role": role,
            }
            for run_id, path, role in zip(selected_ids, scenarios, selected_roles, strict=True)
        ],
    }
    path = root / "matrix.json"
    path.write_text(json.dumps(manifest), encoding="utf-8")
    return path


def _matrix_api():
    # Keep test collection successful before the planned implementation exists.
    from tradingagents.evaluation.scenario_matrix import load_scenario_matrix, run_scenario_matrix

    return load_scenario_matrix, run_scenario_matrix


class CostedHoldRunner:
    def __init__(self, maximum_call_cost: float = 0.01):
        self.maximum_call_cost = maximum_call_cost
        self.calls: list[dict[str, object]] = []

    def run(self, _prompt, **kwargs):
        self.calls.append({
            "scenario_path": Path(kwargs["scenario_path"]).resolve(),
            "workdir": Path(kwargs["workdir"]).resolve(),
            "max_budget_usd": kwargs["max_budget_usd"],
        })
        return {
            "response": "Hold with dated evidence and a clear no-trade reason.",
            "cost_usd": min(self.maximum_call_cost, kwargs["max_budget_usd"]),
            "cost_reported": True,
        }


class FailsSecondRunner(CostedHoldRunner):
    def run(self, prompt, **kwargs):
        if len(self.calls) == 1:
            self.calls.append({
                "scenario_path": Path(kwargs["scenario_path"]).resolve(),
                "workdir": Path(kwargs["workdir"]).resolve(),
                "max_budget_usd": kwargs["max_budget_usd"],
            })
            raise RuntimeError("provider response ended before cost was reported")
        return super().run(prompt, **kwargs)


@pytest.mark.parametrize(
    ("roles", "run_ids"),
    [
        (["development", "holdout"], ["run-1", "run-2"]),
        (["development"] * 3, ["run-1", "run-2", "run-3"]),
        (["development", "development", "holdout"], ["same", "same", "last"]),
    ],
)
def test_matrix_manifest_rejects_missing_release_readiness_requirements(tmp_path, roles, run_ids):
    scenarios = [
        _write_scenario(tmp_path, f"scenario-{index}", symbol=f"S{index}")
        for index in range(len(roles))
    ]
    manifest = _manifest(tmp_path, scenarios, roles=roles, run_ids=run_ids)
    load_scenario_matrix, _ = _matrix_api()

    with pytest.raises(SimulationError):
        load_scenario_matrix(manifest)


def test_matrix_labels_holdout_and_isolates_each_run_output_and_agent_inputs(tmp_path):
    scenarios = [
        _write_scenario(tmp_path, f"scenario-{index}", symbol=f"S{index}")
        for index in range(3)
    ]
    manifest = _manifest(tmp_path, scenarios)
    runner = CostedHoldRunner()
    _, run_scenario_matrix = _matrix_api()

    matrix_dir = run_scenario_matrix(
        manifest, output_root=tmp_path / "matrix-runs", runner=runner
    )
    report = json.loads((matrix_dir / "report.json").read_text(encoding="utf-8"))
    runs = report["runs"]

    assert [item["role"] for item in runs] == ["development", "development", "holdout"]
    assert len({item["run_id"] for item in runs}) == 3
    assert len({item["data_fingerprint"] for item in runs}) == 3
    assert len({item["run_directory"] for item in runs}) == 3
    run_directories = [Path(item["run_directory"]) for item in runs]
    assert all(path.is_dir() for path in run_directories)
    assert [Path(call["scenario_path"]) for call in runner.calls] == [path.resolve() for path in scenarios]
    assert len({call["workdir"] for call in runner.calls}) == 3
    assert [item["universe"] for item in runs] == [["S0"], ["S1"], ["S2"]]
    assert all(item["agent_execution"]["status"] == "completed" for item in runs)


def test_matrix_marks_currency_interval_and_price_basis_mismatches(tmp_path):
    scenarios = [
        _write_scenario(tmp_path, "base-a", symbol="AAA"),
        _write_scenario(tmp_path, "base-b", symbol="BBB"),
        _write_scenario(
            tmp_path,
            "holdout-mismatch",
            symbol="CCC",
            currency="USD",
            interval="5m",
            price_basis="unadjusted close",
        ),
    ]
    manifest = _manifest(tmp_path, scenarios)
    _, run_scenario_matrix = _matrix_api()

    matrix_dir = run_scenario_matrix(
        manifest, output_root=tmp_path / "matrix-runs", runner=CostedHoldRunner()
    )
    runs = json.loads((matrix_dir / "report.json").read_text(encoding="utf-8"))["runs"]

    assert runs[0]["comparability"]["status"] == "comparable"
    mismatched = runs[2]["comparability"]
    assert mismatched["status"] == "not_comparable"
    reasons = " ".join(mismatched["reasons"]).lower()
    assert "currency" in reasons
    assert "interval" in reasons
    assert "basis" in reasons


def test_matrix_enforces_one_aggregate_model_cost_ceiling(tmp_path):
    scenarios = [
        _write_scenario(tmp_path, f"scenario-{index}", symbol=f"S{index}")
        for index in range(3)
    ]
    manifest = _manifest(
        tmp_path, scenarios, total_budget_usd=0.15, min_turn_budget_usd=0.0
    )
    runner = CostedHoldRunner(maximum_call_cost=0.06)
    _, run_scenario_matrix = _matrix_api()

    matrix_dir = run_scenario_matrix(
        manifest, output_root=tmp_path / "matrix-runs", runner=runner
    )
    report = json.loads((matrix_dir / "report.json").read_text(encoding="utf-8"))

    assert report["aggregate_model_cost_usd"] == pytest.approx(0.15)
    assert report["aggregate_model_cost_usd"] <= report["total_budget_usd"]
    assert len(runner.calls) == 3
    assert all(call["max_budget_usd"] > 0 for call in runner.calls)


def test_matrix_stops_after_a_run_fails_without_a_cost_result(tmp_path):
    scenarios = [
        _write_scenario(tmp_path, f"scenario-{index}", symbol=f"S{index}")
        for index in range(3)
    ]
    manifest = _manifest(tmp_path, scenarios)
    runner = FailsSecondRunner()
    _, run_scenario_matrix = _matrix_api()

    matrix_dir = run_scenario_matrix(
        manifest, output_root=tmp_path / "matrix-runs", runner=runner
    )
    report = json.loads((matrix_dir / "report.json").read_text(encoding="utf-8"))

    assert [item["status"] for item in report["runs"]] == [
        "completed", "failed", "skipped_budget_unknown"
    ]
    assert report["aggregate_model_cost_complete"] is False
    assert report["status"] == "partial_cost_unknown"
    assert len(runner.calls) == 2


def test_matrix_cli_exposes_evaluate_agent_matrix(tmp_path, monkeypatch):
    from typer.testing import CliRunner

    import cli.simulation_commands as commands

    scenarios = [_write_scenario(tmp_path, f"scenario-{i}", symbol=f"S{i}") for i in range(3)]
    manifest = _manifest(tmp_path, scenarios)
    matrix_dir = tmp_path / "matrix-output"
    matrix_dir.mkdir()
    (matrix_dir / "report.json").write_text(json.dumps({
        "status": "completed",
        "total_budget_usd": 1.0,
        "aggregate_model_cost_usd": 0.03,
        "runs": [{"run_id": "one", "role": "development", "status": "completed",
                  "comparability": {"status": "comparable"}}],
    }), encoding="utf-8")
    calls = {}

    def fake_run(path, *, output_root=None):
        calls["path"] = Path(path).resolve()
        calls["output_root"] = output_root
        return matrix_dir

    monkeypatch.setattr(commands, "run_scenario_matrix", fake_run)
    result = CliRunner().invoke(
        commands.sim_app,
        ["evaluate-agent-matrix", str(manifest), "--output-root", str(tmp_path / "runs")],
    )

    assert result.exit_code == 0, result.output
    assert "Scenario matrix" in result.output
    assert "model cost: $0.0300 / $1.0000" in result.output
    assert calls["path"] == manifest.resolve()
    assert calls["output_root"] == tmp_path / "runs"
