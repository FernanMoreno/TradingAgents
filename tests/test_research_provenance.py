
from tradingagents.research.models import ResearchItem
from tradingagents.research.provenance import enrich_research_provenance


def _item(*, publisher="Reuters", url="https://www.reuters.com/story", **overrides):
    values = {
        "instrument_isin": "US0378331005",
        "exchange_id": "XNAS",
        "provider": "fixture",
        "source_name": publisher,
        "source_url": url,
        "retrieved_at": "2026-01-08T12:00:00Z",
        "published_at": "2026-01-08T10:00:00Z",
        "kind": "news",
        "content": {"title": "Apple reports quarterly results", "summary": "Dated story."},
        "vintage": "point_in_time",
        "status": "available",
    }
    values.update(overrides)
    return ResearchItem.model_validate(values)


def test_syndicated_copies_count_one_independent_publisher():
    original = _item()
    syndicated = _item(
        publisher="Reuters News",
        url="https://finance.yahoo.com/news/apple-results?utm_source=feed",
    )

    original, syndicated = enrich_research_provenance([original, syndicated])

    assert original.duplicate_group_id == syndicated.duplicate_group_id
    assert original.source_id != syndicated.source_id
    assert original.independent_source_count == syndicated.independent_source_count == 1
    assert original.duplicate_source_ids == [syndicated.source_id]
    assert syndicated.duplicate_source_ids == [original.source_id]
    assert original.event_verification == "unverified"


def test_repeat_publisher_counts_once_and_distinct_publishers_count_separately():
    items = enrich_research_provenance([
        _item(url="https://www.reuters.com/story/one"),
        _item(publisher="Reuters News", url="https://www.reuters.com/story/two"),
        _item(publisher="Bloomberg", url="https://www.bloomberg.com/story"),
    ])

    assert {item.independent_source_count for item in items} == {2}


def test_missing_publication_or_extractable_title_stays_unknown():
    undated = _item(published_at=None)
    untitled = _item(content={"summary": "Text has not been extracted."})

    undated, untitled = enrich_research_provenance([undated, untitled])

    assert undated.source_id
    assert undated.duplicate_group_id is None
    assert undated.independent_source_count is None
    assert undated.event_verification == "unknown"
    assert untitled.duplicate_group_id is None
    assert untitled.independent_source_count is None
    assert untitled.event_verification == "unknown"


def test_source_and_group_ids_are_stable_but_listing_scoped():
    first = _item(url="https://www.reuters.com/story?utm_medium=email")
    stable_copy = _item(url="https://www.reuters.com/story")
    other_venue = _item(exchange_id="XLON", url="https://www.reuters.com/story")
    enriched = enrich_research_provenance([first, other_venue, stable_copy])
    by_venue = {item.exchange_id: item for item in enriched}

    assert by_venue["XNAS"].source_id == by_venue["XLON"].source_id
    assert by_venue["XNAS"].duplicate_group_id != by_venue["XLON"].duplicate_group_id
    again = enrich_research_provenance([stable_copy])[0]
    assert again.source_id == by_venue["XNAS"].source_id
    assert again.duplicate_group_id == by_venue["XNAS"].duplicate_group_id
