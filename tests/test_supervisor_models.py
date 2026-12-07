"""Version and validation boundaries for snapshots exposed over MCP."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest
from pydantic import ValidationError

from tradingagents.supervisor.models import ObservationSource, SupervisorSnapshot


def _valid_payload():
    return {
        "schema_version": 2,
        "generated_at": datetime(2026, 10, 7, tzinfo=timezone.utc),
        "mode": "paper",
        "account_scope": "unknown",
        "sources": [
            {
                "name": "execution_store",
                "reference": "execution_state",
                "freshness": "unknown",
            }
        ],
        "audit_integrity": "unknown",
    }


def test_snapshot_rejects_unknown_schema_version_and_warning_code():
    unsupported = _valid_payload()
    unsupported["schema_version"] = 3
    with pytest.raises(ValidationError):
        SupervisorSnapshot.model_validate(unsupported)

    arbitrary_warning = _valid_payload()
    arbitrary_warning["warnings"] = ["leak arbitrary data"]
    with pytest.raises(ValidationError):
        SupervisorSnapshot.model_validate(arbitrary_warning)


def test_snapshot_rejects_naive_times_and_unknown_scope():
    naive_time = _valid_payload()
    naive_time["generated_at"] = datetime(2026, 10, 7)
    with pytest.raises(ValidationError):
        SupervisorSnapshot.model_validate(naive_time)

    unknown_mode = _valid_payload()
    unknown_mode["mode"] = "both"
    with pytest.raises(ValidationError):
        SupervisorSnapshot.model_validate(unknown_mode)


def test_source_observation_requires_timezone():
    with pytest.raises(ValidationError):
        ObservationSource(
            name="execution_store",
            reference="execution_state",
            observed_at=datetime(2026, 10, 7),
            freshness="fresh",
        )
