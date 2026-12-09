"""Independent, budget-bounded comparisons of blind historical evaluations."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import shutil
import tempfile
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tradingagents.evaluation.traderepublic_agent_evaluator import (
    read_agent_evaluation,
    run_agent_evaluation,
)
from tradingagents.simulation.scenario import SimulationError, load_scenario

_MATRIX_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,79}$")
_RUN_ID = _MATRIX_ID
_ROOT_KEYS = {"schema_version", "matrix_id", "total_budget_usd", "agent", "runs"}
_AGENT_KEYS = {
    "model", "effort", "max_steps", "every_n_bars", "warmup_bars", "min_turn_budget_usd",
}
_REQUIRED_AGENT_KEYS = {"model", "effort", "max_steps", "every_n_bars", "warmup_bars"}
_RUN_KEYS = {"run_id", "scenario", "role", "start_date", "end_date"}
_DEFAULT_MIN_TURN_BUDGET_USD = 0.25


@dataclass(frozen=True)
class MatrixRun:
    run_id: str
    scenario_path: Path
    role: str
    start_date: str | None
    end_date: str | None


@dataclass(frozen=True)
class ScenarioMatrix:
    path: Path
    matrix_id: str
    total_budget_usd: float
    agent: dict[str, Any]
    runs: tuple[MatrixRun, ...]
    manifest_sha256: str


def _object(value: Any, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise SimulationError(f"{where} must be a JSON object")
    return value


def _validate_keys(value: dict[str, Any], allowed: set[str], required: set[str], where: str) -> None:
    missing = required - value.keys()
    extra = value.keys() - allowed
    if missing:
        raise SimulationError(f"{where} is missing: {', '.join(sorted(missing))}")
    if extra:
        raise SimulationError(f"unsupported {where} field(s): {', '.join(sorted(extra))}")


def _date(value: Any, field: str) -> str | None:
    if value is None:
        return None
    if not isinstance(value, str) or not value.strip():
        raise SimulationError(f"{field} must be an ISO date or timestamp")
    try:
        datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        raise SimulationError(f"{field} must be an ISO date or timestamp") from None
    return value.strip()


def _parsed_date(value: str) -> datetime:
    result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if result.tzinfo is None or result.utcoffset() is None:
        return result.replace(tzinfo=timezone.utc)
    return result.astimezone(timezone.utc)


def _budget(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SimulationError(f"{field} must be finite and positive")
    result = float(value)
    if not math.isfinite(result) or result <= 0:
        raise SimulationError(f"{field} must be finite and positive")
    return result


def _minimum_turn_budget(value: Any, field: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise SimulationError(f"{field} must be finite and non-negative")
    result = float(value)
    if not math.isfinite(result) or result < 0:
        raise SimulationError(f"{field} must be finite and non-negative")
    return result


def load_scenario_matrix(path: str | Path) -> ScenarioMatrix:
    """Validate a local matrix manifest and every scenario it references."""
    manifest_path = Path(path).expanduser().resolve()
    try:
        raw = manifest_path.read_bytes()
        value = json.loads(raw.decode("utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise SimulationError(f"cannot read scenario matrix ({type(exc).__name__})") from None
    manifest = _object(value, "scenario matrix")
    _validate_keys(manifest, _ROOT_KEYS, _ROOT_KEYS, "scenario matrix")
    if type(manifest["schema_version"]) is not int or manifest["schema_version"] != 1:
        raise SimulationError("scenario matrix schema_version must be 1")
    matrix_id = manifest["matrix_id"]
    if not isinstance(matrix_id, str) or not _MATRIX_ID.fullmatch(matrix_id):
        raise SimulationError("matrix_id must use 1-80 letters, digits, dot, underscore, or hyphen")
    total_budget = _budget(manifest["total_budget_usd"], "total_budget_usd")

    agent = _object(manifest["agent"], "agent")
    _validate_keys(agent, _AGENT_KEYS, _REQUIRED_AGENT_KEYS, "agent")
    if not isinstance(agent["model"], str) or agent["model"] not in {"sonnet", "opus", "haiku"}:
        raise SimulationError("agent.model must be sonnet, opus, or haiku")
    if not isinstance(agent["effort"], str) or agent["effort"] not in {
        "low", "medium", "high", "xhigh", "max"
    }:
        raise SimulationError("agent.effort must be low, medium, high, xhigh, or max")
    for field, minimum, maximum in (
        ("max_steps", 1, 1000),
        ("every_n_bars", 1, 1000),
        ("warmup_bars", 0, 10000),
    ):
        number = agent[field]
        if type(number) is not int or not minimum <= number <= maximum:
            raise SimulationError(f"agent.{field} must be an integer between {minimum} and {maximum}")
    agent["min_turn_budget_usd"] = _minimum_turn_budget(
        agent.get("min_turn_budget_usd", _DEFAULT_MIN_TURN_BUDGET_USD),
        "agent.min_turn_budget_usd",
    )

    raw_runs = manifest["runs"]
    if not isinstance(raw_runs, list) or len(raw_runs) < 3:
        raise SimulationError("scenario matrix must contain at least three runs")
    runs: list[MatrixRun] = []
    seen_ids: set[str] = set()
    roles: set[str] = set()
    root = manifest_path.parent
    for index, raw_run in enumerate(raw_runs, start=1):
        item = _object(raw_run, f"runs[{index}]")
        required = _RUN_KEYS - {"start_date", "end_date"}
        _validate_keys(item, _RUN_KEYS, required, f"runs[{index}]")
        run_id = item["run_id"]
        if not isinstance(run_id, str) or not _RUN_ID.fullmatch(run_id) or run_id in {".", ".."}:
            raise SimulationError(f"runs[{index}].run_id is invalid")
        if run_id in seen_ids:
            raise SimulationError(f"duplicate matrix run_id: {run_id}")
        seen_ids.add(run_id)
        role = item["role"]
        if not isinstance(role, str) or role not in {"development", "holdout"}:
            raise SimulationError(f"runs[{index}].role must be development or holdout")
        roles.add(role)
        raw_scenario = item["scenario"]
        if (not isinstance(raw_scenario, str) or not raw_scenario.strip()
                or re.match(r"^[A-Za-z][A-Za-z0-9+.-]*://", raw_scenario)):
            raise SimulationError(f"runs[{index}].scenario must name a local scenario file")
        scenario_path = (root / raw_scenario).resolve()
        if not scenario_path.is_relative_to(root) or not scenario_path.is_file():
            raise SimulationError(f"runs[{index}].scenario must resolve to a file inside the matrix directory")
        start_date = _date(item.get("start_date"), f"runs[{index}].start_date")
        end_date = _date(item.get("end_date"), f"runs[{index}].end_date")
        if start_date and end_date:
            start = _parsed_date(start_date)
            end = _parsed_date(end_date)
            if start > end:
                raise SimulationError(f"runs[{index}].start_date must not be after end_date")
        load_scenario(scenario_path)
        runs.append(MatrixRun(run_id, scenario_path, role, start_date, end_date))
    if "holdout" not in roles:
        raise SimulationError("scenario matrix must include at least one holdout run")

    return ScenarioMatrix(
        path=manifest_path,
        matrix_id=matrix_id,
        total_budget_usd=total_budget,
        agent=dict(agent),
        runs=tuple(runs),
        manifest_sha256=hashlib.sha256(raw).hexdigest(),
    )


def _intervals(report: dict[str, Any]) -> tuple[str, ...]:
    values = {
        str(metadata.get("interval")).strip().lower()
        for source in report.get("data_sources", [])
        if isinstance((metadata := source.get("data_metadata")), dict)
        and isinstance(metadata.get("interval"), str)
    }
    return tuple(sorted(values)) or ("unknown",)


def _price_bases(report: dict[str, Any]) -> tuple[str, ...]:
    values = {
        str(item.get("basis", "unknown")).strip().lower()
        for item in report.get("price_adjustment_basis", [])
        if isinstance(item, dict)
    }
    return tuple(sorted(values)) or ("unknown",)


def _benchmark_signature(report: dict[str, Any]) -> tuple[str, str]:
    benchmark = report.get("baselines", {}).get("equal_weight_buy_and_hold", {})
    return str(benchmark.get("status", "unavailable")), str(benchmark.get("method", "unknown"))


def _comparability(reference: dict[str, Any] | None, current: dict[str, Any]) -> dict[str, Any]:
    if reference is None:
        return {"status": "comparable", "reference_run_id": None, "reasons": []}
    reasons = []
    if reference.get("currency") != current.get("currency"):
        reasons.append("portfolio currency differs")
    reference_intervals = _intervals(reference)
    current_intervals = _intervals(current)
    if "unknown" in reference_intervals or "unknown" in current_intervals:
        reasons.append("candle interval metadata unavailable")
    elif reference_intervals != current_intervals:
        reasons.append("candle intervals differ")
    reference_bases = _price_bases(reference)
    current_bases = _price_bases(current)
    if "unknown" in reference_bases or "unknown" in current_bases:
        reasons.append("price adjustment basis unavailable")
    elif reference_bases != current_bases:
        reasons.append("price adjustment basis differs")
    reference_benchmark = _benchmark_signature(reference)
    current_benchmark = _benchmark_signature(current)
    if "unavailable" in {reference_benchmark[0], current_benchmark[0]}:
        reasons.append("benchmark unavailable")
    elif reference_benchmark != current_benchmark:
        reasons.append("benchmark availability or method differs")
    return {
        "status": "not_comparable" if reasons else "comparable",
        "reference_run_id": reference.get("run_id"),
        "reasons": reasons,
    }


def _market_conditions(report: dict[str, Any]) -> dict[str, Any]:
    benchmark = report.get("baselines", {}).get("equal_weight_buy_and_hold", {})
    result = benchmark.get("total_return_pct")
    if not isinstance(result, (int, float)) or isinstance(result, bool):
        direction = "unavailable"
    elif result > 0.25:
        direction = "up"
    elif result < -0.25:
        direction = "down"
    else:
        direction = "flat"
    return {
        "window": report.get("window"),
        "observed_equal_weight_return_pct": result,
        "observed_equal_weight_direction": direction,
        "universe_size": len(report.get("universe", [])),
        "note": "Describes only this scenario window and configured universe.",
    }


def run_scenario_matrix(
    path: str | Path,
    *,
    output_root: str | Path | None = None,
    runner: Any | None = None,
) -> Path:
    """Run independent blind evaluations under one aggregate call-cost ceiling."""
    matrix = load_scenario_matrix(path)
    root = (
        Path(output_root).expanduser().resolve()
        if output_root is not None
        else Path.home() / ".tradingagents" / "scenario-matrices"
    )
    try:
        root.mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        raise SimulationError(f"cannot create matrix output root ({type(exc).__name__})") from None
    destination = root / matrix.matrix_id
    if destination.exists():
        raise SimulationError(f"scenario matrix output already exists: {destination}")
    try:
        temporary = Path(tempfile.mkdtemp(prefix=f".{matrix.matrix_id}.tmp-", dir=root))
    except OSError as exc:
        raise SimulationError(f"cannot create matrix output ({type(exc).__name__})") from None

    run_results: list[dict[str, Any]] = []
    completed_reports: list[dict[str, Any]] = []
    aggregate_cost = 0.0
    aggregate_cost_complete = True
    stop_for_budget: str | None = None
    agent = matrix.agent
    try:
        (temporary / "runs").mkdir()
        shutil.copyfile(matrix.path, temporary / "manifest.json")
        for run in matrix.runs:
            final_run_dir = destination / "runs" / run.run_id
            if stop_for_budget:
                skipped_status = (
                    "skipped_budget_unknown" if stop_for_budget == "unknown"
                    else "skipped_budget_exhausted"
                )
                run_results.append({
                    "run_id": run.run_id,
                    "role": run.role,
                    "status": skipped_status,
                    "universe": [],
                    "data_fingerprint": None,
                    "run_directory": None,
                    "report_path": None,
                    "comparability": {"status": "unavailable", "reference_run_id": None,
                                      "reasons": [
                                          "prior run did not report complete model cost"
                                          if stop_for_budget == "unknown"
                                          else "aggregate model-call budget exhausted"
                                      ]},
                    "market_conditions": None,
                })
                continue
            remaining = matrix.total_budget_usd - aggregate_cost
            if remaining <= 1e-9:
                run_results.append({
                    "run_id": run.run_id,
                    "role": run.role,
                    "status": "skipped_budget_exhausted",
                    "universe": [],
                    "data_fingerprint": None,
                    "run_directory": None,
                    "report_path": None,
                    "comparability": {"status": "unavailable", "reference_run_id": None,
                                      "reasons": ["aggregate model-call budget exhausted"]},
                    "market_conditions": None,
                })
                continue
            try:
                actual_run_dir = run_agent_evaluation(
                    run.scenario_path,
                    output_root=temporary / "runs",
                    run_id=run.run_id,
                    runner=runner,
                    model=agent["model"],
                    effort=agent["effort"],
                    max_steps=agent["max_steps"],
                    every_n_bars=agent["every_n_bars"],
                    warmup_bars=agent["warmup_bars"],
                    max_budget_usd=remaining,
                    min_turn_budget_usd=agent["min_turn_budget_usd"],
                    start_date=run.start_date,
                    end_date=run.end_date,
                )
                run_report = read_agent_evaluation(actual_run_dir)
            except (SimulationError, ValueError) as exc:
                # The failed runner may have incurred a provider charge before
                # its result became unavailable. Never start another run unless
                # the completed evaluation reported its actual cost.
                aggregate_cost_complete = False
                stop_for_budget = "unknown"
                run_results.append({
                    "run_id": run.run_id,
                    "role": run.role,
                    "status": "failed",
                    "error": f"{type(exc).__name__}: {exc}",
                    "universe": [],
                    "data_fingerprint": None,
                    "run_directory": None,
                    "report_path": None,
                    "comparability": {"status": "unavailable", "reference_run_id": None,
                                      "reasons": ["run did not complete"]},
                    "market_conditions": None,
                })
                continue

            run_metrics = run_report.get("metrics", {})
            model_cost = run_metrics.get("model_cost_usd")
            if model_cost is None:
                model_cost = run_metrics.get("model_cost_reported_partial_usd")
            if (isinstance(model_cost, bool) or not isinstance(model_cost, (int, float))
                    or not math.isfinite(float(model_cost)) or model_cost < 0):
                raise SimulationError(f"matrix run {run.run_id} reported invalid model cost")
            aggregate_cost += float(model_cost)
            cost_complete = bool(run_report.get("metrics", {}).get("model_cost_complete"))
            budget_exceeded = aggregate_cost > matrix.total_budget_usd + 0.000001
            if budget_exceeded:
                aggregate_cost_complete = cost_complete
                stop_for_budget = "exhausted"
            if not cost_complete:
                aggregate_cost_complete = False
                stop_for_budget = "unknown"
            completed_reports.append(run_report)
            reference = completed_reports[0] if completed_reports else None
            comparison = _comparability(reference if len(completed_reports) > 1 else None, run_report)
            run_results.append({
                "run_id": run.run_id,
                "role": run.role,
                "status": (
                    "budget_exceeded" if budget_exceeded
                    else "completed" if cost_complete
                    else "completed_cost_unknown"
                ),
                "universe": run_report.get("universe", []),
                "data_fingerprint": run_report.get("fingerprint"),
                "run_directory": str(final_run_dir),
                "report_path": str(final_run_dir / "report.json"),
                "currency": run_report.get("currency"),
                "window": run_report.get("window"),
                "intervals": list(_intervals(run_report)),
                "price_adjustment_basis": list(_price_bases(run_report)),
                "benchmark": run_report.get("baselines", {}).get("equal_weight_buy_and_hold"),
                "model_cost_usd": model_cost,
                "model_cost_complete": cost_complete,
                "agent_execution": run_report.get("agent_execution"),
                "comparability": comparison,
                "market_conditions": _market_conditions(run_report),
            })

        status = "completed"
        if any(item["status"] != "completed" for item in run_results):
            status = "partial"
        if not aggregate_cost_complete:
            status = "partial_cost_unknown"
        if any(item["status"] == "budget_exceeded" for item in run_results):
            status = "partial_budget_exceeded"
        report = {
            "status": status,
            "matrix_id": matrix.matrix_id,
            "manifest_sha256": matrix.manifest_sha256,
            "total_budget_usd": matrix.total_budget_usd,
            "aggregate_model_cost_usd": aggregate_cost,
            "aggregate_model_cost_complete": aggregate_cost_complete,
            "agent": dict(agent),
            "runs": run_results,
            "comparison_reference_run_id": completed_reports[0].get("run_id") if completed_reports else None,
            "label": "Exploratory historical comparison of configured runs; not a forecast of future returns.",
        }
        (temporary / "report.json").write_text(
            json.dumps(report, sort_keys=True, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        os.replace(temporary, destination)
    except OSError as exc:
        shutil.rmtree(temporary, ignore_errors=True)
        raise SimulationError(f"could not write scenario matrix output ({type(exc).__name__})") from None
    except Exception:
        shutil.rmtree(temporary, ignore_errors=True)
        raise
    return destination
