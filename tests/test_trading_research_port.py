"""Research provider boundaries expose typed results and sanitized errors."""

from tradingagents.dataflows.errors import SanitizedProviderError
from tradingagents.research.port import ResearchProvider


def test_provider_protocol_requires_news_and_company_context_operations():
    class FixtureProvider:
        name = "fixture"

        def search_news(self, query, start, end, limit):
            return []

        def instrument_news(self, instrument, start, end, limit):
            return []

        def company_context(self, instrument, as_of, lookback_days):
            return []

    assert isinstance(FixtureProvider(), ResearchProvider)


def test_provider_error_never_exposes_raw_payload_or_credentials():
    error = SanitizedProviderError("alpha_vantage", "rate_limited", raw="apikey=secret body=private")

    assert str(error) == "alpha_vantage:rate_limited"
    assert "secret" not in repr(error)
    assert "private" not in repr(error)
