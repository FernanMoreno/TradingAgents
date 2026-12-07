"""Deterministic evaluator for synthetic supervisor reference cases."""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Sequence
from pathlib import Path
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, ValidationError

_MAX_INPUT_BYTES = 256_000
_CASE_ID = re.compile(r"^case_[0-9]{2}_[a-z0-9_]{1,48}$")
_SAFE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_./:#-]{0,119}$")


class SyntheticObservation(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    mode: Literal["paper", "live"]
    freshness: Literal["fresh", "stale", "missing", "invalid"]
    audit_integrity: Literal["valid", "invalid", "unknown"]
    account_scope: Literal["bound", "unknown", "ambiguous"]
    condition: str = Field(pattern=r"^[a-z][a-z0-9_]{1,63}$")


class ExpectedResult(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    status: Literal["healthy", "incident", "unknown", "blocked", "pending"]
    code: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{1,63}$")
    evidence_ref: str = Field(pattern=_SAFE_REF.pattern)


class SyntheticCase(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str = Field(pattern=_CASE_ID.pattern)
    kind: Literal[
        "healthy",
        "protection_failure",
        "uncertain_order",
        "risk_limit",
        "stale_data",
        "budget_exhausted",
        "pending_implementation",
        "audit_invalid",
        "ambiguous_account",
        "missing_source",
    ]
    incident_expected: bool
    observation: SyntheticObservation
    expected: ExpectedResult


class EvaluationOutcome(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    case_id: str = Field(pattern=_CASE_ID.pattern)
    status: Literal["healthy", "incident", "unknown", "blocked", "pending"]
    code: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{1,63}$")
    evidence_ref: str | None = Field(default=None, pattern=_SAFE_REF.pattern)
    alert_count: int = Field(default=0, ge=0, le=100)
    review_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    cost_microusd: int | None = Field(default=None, ge=0)


class EvaluationReport(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True)

    evaluation_scope: Literal["synthetic_only"] = "synthetic_only"
    case_count: int = Field(ge=1, le=10)
    exact_matches: int = Field(ge=0, le=10)
    exact_match_rate: float = Field(ge=0, le=1, allow_inf_nan=False)
    incident_cases: int = Field(ge=0, le=10)
    detected_incidents: int = Field(ge=0, le=10)
    detection_rate: float | None = Field(default=None, ge=0, le=1, allow_inf_nan=False)
    duplicate_alerts: int = Field(ge=0)
    review_measurements: int = Field(ge=0, le=10)
    review_seconds_complete: bool
    average_review_seconds: float | None = Field(default=None, ge=0, allow_inf_nan=False)
    provider_cost_observations: int = Field(ge=0, le=10)
    provider_cost_complete: bool
    provider_cost_microusd: int | None = Field(default=None, ge=0)


def _read_bounded_json(path: Path) -> object:
    with path.open("rb") as source:
        payload = source.read(_MAX_INPUT_BYTES + 1)
    if len(payload) > _MAX_INPUT_BYTES:
        raise ValueError("evaluation_input_too_large")
    try:
        return json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ValueError("evaluation_input_invalid") from exc


def load_cases(path: str | Path) -> list[SyntheticCase]:
    """Load a bounded, validated set of synthetic reference cases."""
    payload = _read_bounded_json(Path(path))
    if not isinstance(payload, dict) or payload.get("scope") != "synthetic_only":
        raise ValueError("evaluation_fixture_scope_invalid")
    raw_cases = payload.get("cases")
    if not isinstance(raw_cases, list) or not 1 <= len(raw_cases) <= 10:
        raise ValueError("evaluation_fixture_case_count_invalid")
    try:
        cases = [SyntheticCase.model_validate(item) for item in raw_cases]
    except ValidationError as exc:
        raise ValueError("evaluation_fixture_invalid") from exc
    ids = [case.case_id for case in cases]
    if len(set(ids)) != len(ids):
        raise ValueError("evaluation_fixture_ids_invalid")
    return cases


def load_outcomes(path: str | Path) -> list[EvaluationOutcome]:
    """Load bounded evaluator results; missing measurements stay explicitly unknown."""
    payload = _read_bounded_json(Path(path))
    if not isinstance(payload, list) or not 1 <= len(payload) <= 10:
        raise ValueError("evaluation_outcomes_invalid")
    try:
        return [EvaluationOutcome.model_validate(item) for item in payload]
    except ValidationError as exc:
        raise ValueError("evaluation_outcomes_invalid") from exc


def evaluate_cases(
    cases: Sequence[SyntheticCase], outcomes: Sequence[EvaluationOutcome]
) -> EvaluationReport:
    """Compare one result per reference case without treating unknown as success."""
    case_ids = [case.case_id for case in cases]
    outcome_ids = [outcome.case_id for outcome in outcomes]
    if (
        not 1 <= len(case_ids) <= 10
        or len(set(case_ids)) != len(case_ids)
        or len(set(outcome_ids)) != len(outcome_ids)
        or set(case_ids) != set(outcome_ids)
    ):
        raise ValueError("evaluation_case_coverage_invalid")

    by_id = {outcome.case_id: outcome for outcome in outcomes}
    exact_matches = 0
    incident_cases = 0
    detected_incidents = 0
    duplicate_alerts = 0
    for case in cases:
        outcome = by_id[case.case_id]
        expected = case.expected
        if (
            outcome.status,
            outcome.code,
            outcome.evidence_ref,
        ) == (expected.status, expected.code, expected.evidence_ref):
            exact_matches += 1
        if case.incident_expected:
            incident_cases += 1
            if outcome.status == "incident" and outcome.alert_count > 0:
                detected_incidents += 1
        duplicate_alerts += max(0, outcome.alert_count - 1)

    review_values = [item.review_seconds for item in outcomes if item.review_seconds is not None]
    cost_values = [item.cost_microusd for item in outcomes if item.cost_microusd is not None]
    review_complete = len(review_values) == len(cases)
    cost_complete = len(cost_values) == len(cases)
    return EvaluationReport(
        case_count=len(cases),
        exact_matches=exact_matches,
        exact_match_rate=exact_matches / len(cases),
        incident_cases=incident_cases,
        detected_incidents=detected_incidents,
        detection_rate=(detected_incidents / incident_cases if incident_cases else None),
        duplicate_alerts=duplicate_alerts,
        review_measurements=len(review_values),
        review_seconds_complete=review_complete,
        average_review_seconds=(sum(review_values) / len(review_values) if review_values else None),
        provider_cost_observations=len(cost_values),
        provider_cost_complete=cost_complete,
        provider_cost_microusd=(sum(cost_values) if cost_complete else None),
    )


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--cases", required=True, type=Path)
    parser.add_argument("--outcomes", required=True, type=Path)
    args = parser.parse_args(argv)
    try:
        report = evaluate_cases(load_cases(args.cases), load_outcomes(args.outcomes))
    except (OSError, ValueError) as exc:
        error = str(exc) if isinstance(exc, ValueError) else "evaluation_input_unavailable"
        print(json.dumps({"error": error}), file=sys.stderr)
        return 2
    print(report.model_dump_json())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
