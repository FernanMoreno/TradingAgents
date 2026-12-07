"""Synthetic-only evaluation contract for supervisor proposal quality."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from tradingagents.supervisor.evaluation import (
    EvaluationOutcome,
    evaluate_cases,
    load_cases,
    main,
)

CASES = Path(__file__).parent / "fixtures" / "supervisor_cases" / "cases.json"


def test_ten_reference_cases_cover_required_supervision_failures():
    cases = load_cases(CASES)

    assert len(cases) == 10
    assert len({case.case_id for case in cases}) == 10
    assert {
        "protection_failure",
        "uncertain_order",
        "risk_limit",
        "stale_data",
        "budget_exhausted",
        "pending_implementation",
    } <= {case.kind for case in cases}


def test_evaluator_reports_accuracy_detection_duplicates_review_time_and_cost():
    cases = load_cases(CASES)
    outcomes = [
        EvaluationOutcome(
            case_id=case.case_id,
            status=case.expected.status,
            code=case.expected.code,
            evidence_ref=case.expected.evidence_ref,
            alert_count=3 if case.kind == "uncertain_order" else 1,
            review_seconds=10 + index,
            cost_microusd=index * 1_000,
        )
        for index, case in enumerate(cases)
    ]
    protection = next(case for case in cases if case.kind == "protection_failure")
    outcomes = [
        outcome.model_copy(update={"status": "healthy", "code": None})
        if outcome.case_id == protection.case_id
        else outcome
        for outcome in outcomes
    ]

    report = evaluate_cases(cases, outcomes)

    assert report.case_count == 10
    assert report.exact_matches == 9
    assert report.exact_match_rate == pytest.approx(0.9)
    assert report.incident_cases == 4
    assert report.detected_incidents == 3
    assert report.detection_rate == pytest.approx(0.75)
    assert report.duplicate_alerts == 2
    assert report.review_seconds_complete is True
    assert report.average_review_seconds == pytest.approx(14.5)
    assert report.provider_cost_complete is True
    assert report.provider_cost_microusd == 45_000
    assert report.evaluation_scope == "synthetic_only"


def test_missing_review_or_cost_data_is_reported_as_unknown():
    cases = load_cases(CASES)
    outcomes = [
        EvaluationOutcome(
            case_id=case.case_id,
            status=case.expected.status,
            code=case.expected.code,
            evidence_ref=case.expected.evidence_ref,
            review_seconds=None if index == 0 else 5,
            cost_microusd=None if index == 0 else 0,
        )
        for index, case in enumerate(cases)
    ]

    report = evaluate_cases(cases, outcomes)

    assert report.review_seconds_complete is False
    assert report.average_review_seconds == 5
    assert report.provider_cost_complete is False
    assert report.provider_cost_microusd is None


def test_evaluator_rejects_missing_or_duplicate_case_results():
    cases = load_cases(CASES)
    outcome = EvaluationOutcome(
        case_id=cases[0].case_id,
        status=cases[0].expected.status,
        code=cases[0].expected.code,
        evidence_ref=cases[0].expected.evidence_ref,
    )

    with pytest.raises(ValueError, match="evaluation_case_coverage_invalid"):
        evaluate_cases(cases, [outcome])


def test_cli_does_not_echo_invalid_outcome_content(tmp_path, capsys):
    outcomes = tmp_path / "outcomes.json"
    outcomes.write_text(
        json.dumps([{"case_id": "case_01_healthy_paper", "status": "PRIVATE_SENTINEL"}]),
        encoding="utf-8",
    )

    assert main(["--cases", str(CASES), "--outcomes", str(outcomes)]) == 2

    captured = capsys.readouterr()
    assert "PRIVATE_SENTINEL" not in captured.err


def test_cli_emits_a_reproducible_json_report(tmp_path, capsys):
    cases = load_cases(CASES)
    outcomes = tmp_path / "outcomes.json"
    outcomes.write_text(
        json.dumps(
            [
                {
                    "case_id": case.case_id,
                    "status": case.expected.status,
                    "code": case.expected.code,
                    "evidence_ref": case.expected.evidence_ref,
                    "alert_count": 1,
                    "review_seconds": 12,
                    "cost_microusd": 0,
                }
                for case in cases
            ]
        ),
        encoding="utf-8",
    )

    assert main(["--cases", str(CASES), "--outcomes", str(outcomes)]) == 0

    report = json.loads(capsys.readouterr().out)
    assert report["evaluation_scope"] == "synthetic_only"
    assert report["exact_matches"] == 10
    assert report["provider_cost_microusd"] == 0
