"""Typed, bounded research records preserve provenance and point-in-time vintage."""

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from tradingagents.research.models import ResearchBundle, ResearchItem


def _item(**overrides):
    value = {
        "instrument_isin": "US0378331005",
        "exchange_id": "XNAS",
        "provider": "fixture",
        "source_name": "Fixture Publisher",
        "source_url": "https://example.test/story",
        "retrieved_at": "2026-01-08T12:00:00Z",
        "published_at": "2026-01-08T10:00:00Z",
        "kind": "news",
        "content": {"title": "Dated event", "summary": "A bounded summary."},
        "vintage": "point_in_time",
        "status": "available",
    }
    value.update(overrides)
    return value


def test_research_item_normalizes_timestamps_and_keeps_source_identity():
    item = ResearchItem.model_validate(_item())

    assert item.instrument_isin == "US0378331005"
    assert item.retrieved_at.tzinfo == timezone.utc
    assert item.published_at == datetime(2026, 1, 8, 10, tzinfo=timezone.utc)
    assert item.vintage == "point_in_time"


def test_research_item_rejects_unknown_fields_missing_provider_and_oversized_content():
    with pytest.raises(ValidationError):
        ResearchItem.model_validate(_item(raw_response="credentials=secret"))
    with pytest.raises(ValidationError):
        ResearchItem.model_validate(_item(provider=""))
    with pytest.raises(ValidationError):
        ResearchItem.model_validate(_item(content={"summary": "x" * 70000}))


def test_research_bundle_requires_exact_identity_and_decision_time():
    bundle = ResearchBundle.model_validate({
        "instrument": {"isin": "US0378331005", "exchange_id": "XNAS", "currency": "USD"},
        "decision_time": "2026-01-08T12:00:00Z",
        "history": [], "indicators": {}, "news": [ResearchItem.model_validate(_item())],
        "company_context": [], "coverage_gaps": [], "fingerprint": "sha256:fixture",
    })

    assert bundle.decision_time.tzinfo == timezone.utc
    assert bundle.news[0].provider == "fixture"
    with pytest.raises(ValidationError):
        ResearchBundle.model_validate({"instrument": {}, "decision_time": "not-a-date"})
