"""The event poll sees fresh, structured SEC filings without changing old news behavior."""

from datetime import datetime, timezone

import tradingagents.dataflows.sec_edgar as edgar

SUBMISSIONS = {
    "filings": {"recent": {
        "form": ["8-K", "10-Q", "8-K/A"],
        "filingDate": ["2026-10-08", "2026-10-08", "2026-10-07"],
        "acceptanceDateTime": [
            "2026-10-08T14:01:00.000Z", "2026-10-08T14:00:00.000Z",
            "2026-10-07T19:30:00.000Z",
        ],
        "accessionNumber": ["0000320193-26-000201", "0000320193-26-000200",
                            "0000320193-26-000199"],
        "primaryDocument": ["new.htm", "quarter.htm", "amendment.htm"],
        "items": ["2.02,9.01", "", "5.02"],
    }},
}


def test_structured_filings_include_accession_acceptance_and_items(monkeypatch):
    monkeypatch.setattr(edgar, "cik_for", lambda _ticker: "0000320193")
    monkeypatch.setattr(edgar, "_cached_json", lambda *args, **kwargs: SUBMISSIONS)

    filings = edgar.fetch_recent_8k_filings("AAPL", after=0, max_age_seconds=60)

    assert [(item.accession, item.form, item.item_codes) for item in filings] == [
        ("0000320193-26-000201", "8-K", ("2.02", "9.01")),
        ("0000320193-26-000199", "8-K/A", ("5.02",)),
    ]
    assert filings[0].accepted_at == datetime(
        2026, 10, 8, 14, 1, tzinfo=timezone.utc
    ).timestamp()
    assert filings[0].link.endswith("/000032019326000201/new.htm")


def test_event_cache_reuses_fresh_file_and_refreshes_stale_submissions(
        tmp_path, monkeypatch):
    cache = tmp_path / "cache"
    monkeypatch.setattr(edgar, "get_config", lambda: {"data_cache_dir": str(cache)})
    now = 1_800_000_000.0
    monkeypatch.setattr(edgar.time, "time", lambda: now)
    requests = []
    monkeypatch.setattr(edgar, "_fetch_json", lambda url: requests.append(url) or SUBMISSIONS)
    path = cache / "sec_edgar" / "submissions_0000320193.json"
    path.parent.mkdir(parents=True)
    path.write_text('{"old": true}', encoding="utf-8")
    import os
    os.utime(path, (now - 10, now - 10))

    assert edgar._cached_json_uncached("https://sec.test/submissions", path.name,
                                       max_age_seconds=30) == {"old": True}
    assert requests == []

    os.utime(path, (now - 31, now - 31))
    assert edgar._cached_json_uncached("https://sec.test/submissions", path.name,
                                       max_age_seconds=30) == SUBMISSIONS
    assert requests == ["https://sec.test/submissions"]


def test_fresh_event_poll_is_visible_to_regular_news_evidence(tmp_path, monkeypatch):
    monkeypatch.setattr(edgar, "get_config", lambda: {"data_cache_dir": str(tmp_path)})
    monkeypatch.setattr(edgar, "cik_for", lambda _ticker: "0000320193")
    requests = []
    monkeypatch.setattr(edgar, "_fetch_json", lambda url: requests.append(url) or SUBMISSIONS)
    from tradingagents.dataflows.stockstats_utils import ohlcv_scope

    with ohlcv_scope():
        event_filings = edgar.fetch_recent_8k_filings(
            "AAPL", after=0, max_age_seconds=300
        )
        news_items = edgar.fetch_8k_items("AAPL", "2026-10-08", "2026-10-08")

    assert [filing.accession for filing in event_filings] == [
        "0000320193-26-000201", "0000320193-26-000199"
    ]
    assert len(news_items) == 1
    assert news_items[0].link.endswith("/000032019326000201/new.htm")
    assert requests == ["https://data.sec.gov/submissions/CIK0000320193.json"]
