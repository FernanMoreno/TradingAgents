"""SEC 8-K filings as tier-1 evidence, point-in-time."""

import pytest

import tradingagents.dataflows.sec_edgar as edgar
from tradingagents.evidence.source_tiers import source_tier

SUBMISSIONS = {
    "filings": {
        "recent": {
            "form": ["8-K", "10-Q", "8-K/A", "8-K", "8-K"],
            "filingDate": ["2026-09-22", "2026-09-20", "2026-09-19", "2026-08-01", "2026-09-30"],
            "accessionNumber": ["0000320193-26-000101", "0000320193-26-000100",
                                "0000320193-26-000099", "0000320193-26-000050",
                                "0000320193-26-000120"],
            "primaryDocument": ["a8k.htm", "q.htm", "a8ka.htm", "old.htm", "future.htm"],
            "items": ["2.02,9.01", "", "5.02", "8.01", "1.01"],
        }
    }
}


@pytest.fixture()
def fake_edgar(monkeypatch):
    monkeypatch.setattr(edgar, "cik_for", lambda t: "0000320193")
    monkeypatch.setattr(edgar, "_cached_json", lambda url, name: SUBMISSIONS)


@pytest.mark.unit
def test_only_8k_filings_inside_the_window(fake_edgar):
    items = edgar.fetch_8k_items("AAPL", "2026-09-15", "2026-09-25")
    # 10-Q excluded, August 8-K before the window, September 30 after it (no look-ahead).
    assert [i.pub_date.strftime("%Y-%m-%d") for i in items] == ["2026-09-22", "2026-09-19"]


@pytest.mark.unit
def test_8k_items_are_named_and_link_to_sec(fake_edgar):
    first = edgar.fetch_8k_items("AAPL", "2026-09-15", "2026-09-25")[0]
    assert "Results of Operations" in first.title
    assert first.publisher == "SEC EDGAR"
    assert first.link == "https://www.sec.gov/Archives/edgar/data/320193/000032019326000101/a8k.htm"
    assert source_tier(first.publisher, first.link) == 1


@pytest.mark.unit
def test_unknown_filer_yields_nothing(monkeypatch):
    monkeypatch.setattr(edgar, "cik_for", lambda t: None)
    assert edgar.fetch_8k_items("ZZZZ", "2026-09-15", "2026-09-25") == []
