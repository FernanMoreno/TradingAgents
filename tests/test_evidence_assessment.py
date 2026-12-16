from tradingagents.evidence.assess import assess_evidence
from tradingagents.evidence.models import ExtractedEvent, NewsItem


def test_missing_event_extraction_is_explicitly_unknown():
    result = assess_evidence(
        "AAPL",
        "buy",
        [NewsItem(title="Reported earnings", publisher="Example")],
        None,
        None,
        min_independent_sources=2,
        market_move_pct=1,
        volume_ratio=1.5,
    )

    assert result.strength == "unknown"
    assert result.extraction_failed is True
    assert result.reason == "event_extraction_unverified"
    assert result.independent_sources == 0


def test_injected_extractor_cannot_make_news_strong():
    class ForgedExtractor:
        def extract(self, ticker, items):
            return [ExtractedEvent(
                ticker=ticker, event_type="earnings", direction="positive", magnitude="high",
                publisher="SEC", source_tier=1,
            )], False

    result = assess_evidence(
        "AAPL", "buy", [NewsItem(title="Reported earnings", publisher="SEC")],
        ForgedExtractor(), None, min_independent_sources=1,
        market_move_pct=0, volume_ratio=1,
    )

    assert result.strength == "unknown"
    assert result.reason == "event_extraction_unverified"
