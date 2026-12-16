"""Bounded, dated decision memory is structured and subordinate to current state."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import pytest
from pydantic import ValidationError

from tradingagents.evaluation.decision_context import (
    DecisionContextPolicy,
    DecisionMemoryRecord,
    DecisionRecordInput,
    build_decision_context,
    normalize_candidate_isins,
    select_decision_records,
)

_NOW = datetime(2026, 11, 1, tzinfo=timezone.utc)
_APPLE = "US0378331005"
_SAP = "DE0007164600"


def _record(
    decision_id: str,
    *,
    as_of: datetime = _NOW,
    isin: str = _APPLE,
    action: str = "hold",
    summary: str = "Maintain the thesis only while the cited evidence remains valid.",
):
    return DecisionMemoryRecord(
        decision_id=decision_id,
        as_of=as_of,
        created_at=as_of,
        instruments=[{"isin": isin, "exchange_id": "XNAS"}],
        action=action,
        thesis_summary=summary,
        evidence_refs=[{
            "provider": "fixture",
            "fingerprint": f"sha256:{decision_id}",
            "published_at": as_of,
            "observed_at": as_of,
        }],
        order_refs=[],
        outcome="pending",
        source_fingerprint=f"context:{decision_id}",
    )


def test_decision_record_rejects_unbounded_article_content_and_credentials():
    base = _record("decision-1").model_dump(mode="json")

    assert DecisionMemoryRecord.model_validate(base).decision_id == "decision-1"

    with pytest.raises(ValidationError):
        DecisionMemoryRecord.model_validate({**base, "article_body": "untrusted article"})
    with pytest.raises(ValidationError):
        DecisionMemoryRecord.model_validate({**base, "session_token": "secret"})


def test_decision_summary_accepts_richer_agent_briefs_but_remains_bounded():
    summary = "x" * 2500
    stored = _record("long-summary", summary=summary)
    supplied = DecisionRecordInput(
        decision_id="long-summary-input",
        instruments=[{"isin": _APPLE, "exchange_id": "XNAS"}],
        action="hold",
        thesis_summary=summary,
    )

    assert len(stored.thesis_summary) == len(supplied.thesis_summary) == 2500
    with pytest.raises(ValidationError):
        _record("too-long", summary="x" * 4001)


def test_decision_input_joins_known_summary_continuations_but_forbids_other_extras():
    raw = {
        "decision_id": "continued-summary",
        "instruments": [{"isin": _APPLE, "exchange_id": "XNAS"}],
        "action": "hold",
        "thesis_summary": "A" * 1500,
        "thesis_summary2": "B" * 1000,
    }
    record = DecisionRecordInput.model_validate(raw)

    assert record.thesis_summary == "A" * 1500 + "\n" + "B" * 1000
    assert len(record.thesis_summary) == 2501
    with pytest.raises(ValidationError):
        DecisionRecordInput.model_validate({**raw, "unknown_extra": "not accepted"})
    with pytest.raises(ValidationError):
        DecisionRecordInput.model_validate({
            **raw, "thesis_summary": "A" * 3000, "thesis_summary2": "B" * 1001,
        })


def test_context_excludes_future_records_and_marks_stale_records():
    fresh = _record("fresh", as_of=_NOW - timedelta(days=2))
    stale = _record("stale", as_of=_NOW - timedelta(days=120), isin=_SAP)
    future = _record("future", as_of=_NOW + timedelta(days=1))
    policy = DecisionContextPolicy(stale_after_days=30)

    selected = select_decision_records(
        [fresh, stale, future], decision_time=_NOW, candidate_isins=[_SAP], policy=policy
    )

    assert [item["decision_id"] for item in selected["records"]] == ["stale", "fresh"]
    assert selected["records"][0]["stale"] is True
    assert selected["records"][1]["stale"] is False
    assert "future" in selected["omitted_ids"]


def test_context_attaches_only_available_server_evaluation_results():
    result = {
        "decision_id": "available",
        "available_as_of": _NOW.isoformat().replace("+00:00", "Z"),
        "environment": "shadow",
        "execution_status": "partially_filled",
    }
    future = {
        "decision_id": "future-result",
        "available_as_of": (_NOW + timedelta(days=1)).isoformat().replace("+00:00", "Z"),
        "environment": "shadow",
        "execution_status": "filled",
    }
    selected = select_decision_records(
        [_record("available"), _record("future-result")],
        decision_time=_NOW,
        execution_results=[result, future],
    )

    rows = {item["decision_id"]: item for item in selected["records"]}
    assert rows["available"]["execution_result"] == result
    assert "execution_result" not in rows["future-result"]


def test_context_selection_is_relevant_deterministic_and_within_server_budget():
    records = [
        _record("unrelated-new", as_of=_NOW - timedelta(days=1), isin=_SAP),
        _record("candidate-old", as_of=_NOW - timedelta(days=3), summary="x" * 180),
        _record("candidate-new", as_of=_NOW - timedelta(days=2), summary="y" * 180),
    ]
    policy = DecisionContextPolicy(max_records=2, max_serialized_bytes=2400)
    first = select_decision_records(records, decision_time=_NOW, candidate_isins=[_APPLE], policy=policy)
    second = select_decision_records(records, decision_time=_NOW, candidate_isins=[_APPLE], policy=policy)

    assert first == second
    assert [item["decision_id"] for item in first["records"]] == [
        "candidate-new", "candidate-old"
    ]
    assert first["context_budget"]["serialized_bytes"] <= 2400
    assert len(first["records"]) <= 2
    assert "unrelated-new" in first["omitted_ids"]


def test_current_account_and_mandate_remain_authoritative_over_prior_records():
    current_account = {
        "available_cash": {"amount": "125.00", "currency": "EUR"},
        "positions": [{"isin": _SAP, "quantity": "4"}],
        "orders": [],
        "observed_at": _NOW.isoformat(),
    }
    mandate = {"max_position_pct": 10, "order_mode": "manual"}
    stale_record = _record(
        "old-position",
        as_of=_NOW - timedelta(days=120),
        action="buy",
        summary="The prior holding was 20 units; recheck current broker state.",
    )

    context = build_decision_context(
        account_snapshot=current_account,
        risk_mandate=mandate,
        candidate_briefs=[],
        records=[stale_record],
        decision_time=_NOW,
        policy=DecisionContextPolicy(stale_after_days=30),
    )

    assert context["account_snapshot"] == current_account
    assert context["risk_mandate"] == mandate
    assert context["prior_records"][0]["stale"] is True
    assert context["context_budget"]["selected_ids"] == ["old-position"]


def test_candidate_isins_are_normalized_deduplicated_and_bounded():
    assert normalize_candidate_isins([f" {_APPLE.lower()} ", _APPLE]) == [_APPLE]
    with pytest.raises(ValueError, match="ISIN"):
        normalize_candidate_isins(["bad"])
    with pytest.raises(ValueError, match="20"):
        normalize_candidate_isins([_APPLE] * 21)


def test_agent_record_has_explicit_invalidation_and_server_owned_provenance():
    supplied = DecisionRecordInput(
        decision_id="decision-structured",
        instruments=[{"isin": _APPLE, "exchange_id": "XNAS"}],
        action="buy",
        thesis_summary="Buy only while the dated earnings catalyst supports growth.",
        invalidation_conditions=["Close below the 200-day average on elevated volume."],
        evidence_refs=[],
    )

    assert supplied.invalidation_conditions[0].startswith("Close below")
    assert not {"as_of", "created_at", "source_fingerprint"}.intersection(
        DecisionRecordInput.model_json_schema()["properties"]
    )
    assert not {"order_refs", "outcome"}.intersection(
        DecisionRecordInput.model_json_schema()["properties"]
    )
    for field, value in (("order_refs", [{"order_id": "client-order", "status": "filled",
                                           "observed_at": "2026-12-14T10:00:00Z"}]),
                         ("outcome", "filled")):
        with pytest.raises(ValidationError):
            DecisionRecordInput.model_validate({**supplied.model_dump(), field: value})
