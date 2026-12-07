"""Fail-closed parsing of the Hermes one-shot usage report."""

from __future__ import annotations

import json
from decimal import Decimal
from pathlib import Path

import pytest

from tradingagents.supervisor.budget import UsageReportError, parse_usage_report, read_usage_file

_FIXTURE = Path(__file__).parent / "fixtures" / "supervisor_usage" / "complete.json"


def test_usage_parser_uses_complete_totals_including_auxiliary_calls():
    report = parse_usage_report(json.loads(_FIXTURE.read_text(encoding="utf-8")))

    assert report.provider == "test-provider"
    assert report.model == "test-model"
    assert report.api_calls == 3
    assert report.auxiliary_api_calls == 1
    assert report.estimated_cost_usd == Decimal("0.025")
    assert report.input_tokens == 110
    assert report.output_tokens == 35
    assert report.total_tokens == 145
    assert report.outcome == "completed"


def test_usage_parser_rejects_missing_auxiliary_totals_and_unknown_cost():
    payload = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    del payload["total_including_auxiliary"]
    with pytest.raises(UsageReportError, match="usage_report_incomplete"):
        parse_usage_report(payload)

    payload = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    payload["total_including_auxiliary"]["estimated_cost_usd"] = None
    with pytest.raises(UsageReportError, match="usage_report_incomplete"):
        parse_usage_report(payload)


def test_usage_file_missing_truncated_or_oversized_is_unknown(tmp_path):
    with pytest.raises(UsageReportError, match="usage_report_unavailable"):
        read_usage_file(tmp_path / "missing.json")

    truncated = tmp_path / "truncated.json"
    truncated.write_text("{", encoding="utf-8")
    with pytest.raises(UsageReportError, match="usage_report_incomplete"):
        read_usage_file(truncated)

    oversized = tmp_path / "oversized.json"
    oversized.write_text(" " * (256_001), encoding="utf-8")
    with pytest.raises(UsageReportError, match="usage_report_incomplete"):
        read_usage_file(oversized)


def test_usage_file_rejects_symlinks(tmp_path):
    redirected = tmp_path / "usage.json"
    redirected.symlink_to(_FIXTURE)

    with pytest.raises(UsageReportError, match="usage_report_unavailable"):
        read_usage_file(redirected)


def test_usage_parser_accepts_complete_accounting_for_interrupted_run():
    payload = json.loads(_FIXTURE.read_text(encoding="utf-8"))
    payload.update(completed=False, failed=False, partial=False, interrupted=True)

    report = parse_usage_report(payload)

    assert report.outcome == "interrupted"
    assert report.api_calls == 3
