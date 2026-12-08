"""Provider records are filtered without inventing timestamps or look-ahead."""

from datetime import datetime, timezone

from tradingagents.research.models import ResearchItem
from tradingagents.research.normalization import filter_point_in_time, normalize_timestamp


def _item(item_id, *, vintage="point_in_time", published_at="2026-01-07T12:00:00Z"):
    return ResearchItem(
        instrument_isin="US0378331005",
        exchange_id="XNAS",
        provider="fixture",
        source_name="Fixture",
        retrieved_at="2026-01-08T12:00:00Z",
        published_at=published_at,
        kind="news",
        content={"title": item_id},
        vintage=vintage,
        status="available",
    )


def test_timestamp_parser_keeps_utc_and_does_not_infer_missing_observation_time():
    assert normalize_timestamp("2026-01-08T12:00:00+02:00") == datetime(
        2026, 1, 8, 10, tzinfo=timezone.utc
    )
    assert normalize_timestamp(None) is None


def test_point_in_time_filter_excludes_future_current_only_unknown_and_out_of_window_items():
    items = [
        _item("prior"),
        _item("future", published_at="2026-01-09T12:00:00Z"),
        _item("current", vintage="current_snapshot", published_at="2026-01-06T12:00:00Z"),
        _item("unknown-time", published_at=None),
        _item("too-old", published_at="2025-12-01T00:00:00Z"),
    ]

    result = filter_point_in_time(
        items,
        decision_time="2026-01-08T12:00:00Z",
        requested_from="2026-01-01",
        requested_to="2026-01-08",
    )

    assert [item.content["title"] for item in result.items] == ["prior"]
    assert {item.reason for item in result.excluded} == {
        "after_decision_time", "current_only", "missing_source_timestamp", "outside_requested_window",
    }
