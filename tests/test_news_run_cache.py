"""News fetched and extracted once per ticker run (spec 013)."""

import threading
import time
from datetime import datetime, timezone

import pytest

import tradingagents.dataflows.stockstats_utils as su
from tradingagents.dataflows import sec_edgar, yfinance_news
from tradingagents.evidence.models import NewsItem
from tradingagents.evidence.quarantine import ExtractedItem, ExtractionBatch, QuarantineExtractor


def _article(title, day):
    ts = int(datetime(2026, 9, day, 12, tzinfo=timezone.utc).timestamp())
    return {"content": {"title": title, "summary": "s", "provider": {"displayName": "Reuters"},
                        "canonicalUrl": {"url": f"https://www.reuters.com/{title}"},
                        "pubDate": datetime.fromtimestamp(ts, timezone.utc).isoformat()}}


@pytest.fixture()
def yahoo(monkeypatch):
    calls = []

    class Ticker:
        def __init__(self, symbol):
            self.symbol = symbol

        def get_news(self, count=None):
            calls.append((self.symbol, count))
            return [_article("early", 10), _article("late", 24)]

    monkeypatch.setattr(yfinance_news.yf, "Ticker", Ticker)
    return calls


# --- raw news --------------------------------------------------------------------------------


@pytest.mark.unit
def test_one_yahoo_call_serves_every_window_in_a_run(yahoo):
    with su.ohlcv_scope():
        evidence = yfinance_news.fetch_news_items("AAPL", "2026-09-18", "2026-09-25")
        wide = yfinance_news.fetch_news_items("AAPL", "2026-09-01", "2026-09-25")
        text = yfinance_news.get_news_yfinance("AAPL", "2026-09-18", "2026-09-25")
    assert len(yahoo) == 1
    assert [i.title for i in evidence] == ["late"]
    assert [i.title for i in wide] == ["early", "late"]
    assert "late" in text and "early" not in text


@pytest.mark.unit
def test_no_reuse_outside_a_scope_or_across_scopes(yahoo):
    yfinance_news.fetch_news_items("AAPL", "2026-09-18", "2026-09-25")
    yfinance_news.fetch_news_items("AAPL", "2026-09-18", "2026-09-25")
    with su.ohlcv_scope():
        yfinance_news.fetch_news_items("AAPL", "2026-09-18", "2026-09-25")
    with su.ohlcv_scope():
        yfinance_news.fetch_news_items("AAPL", "2026-09-18", "2026-09-25")
    assert len(yahoo) == 4


@pytest.mark.unit
def test_different_tickers_are_not_shared(yahoo):
    with su.ohlcv_scope():
        yfinance_news.fetch_news_items("AAPL", "2026-09-18", "2026-09-25")
        yfinance_news.fetch_news_items("MSFT", "2026-09-18", "2026-09-25")
    assert [s for s, _ in yahoo] == ["AAPL", "MSFT"]


# --- EDGAR JSON ----------------------------------------------------------------------------


@pytest.mark.unit
def test_edgar_json_is_read_once_per_run(tmp_path, monkeypatch):
    monkeypatch.setattr(sec_edgar, "get_config", lambda: {"data_cache_dir": str(tmp_path)})
    fetches = []
    monkeypatch.setattr(sec_edgar, "_fetch_json", lambda url: fetches.append(url) or {"ok": 1})
    reads = []
    real = sec_edgar.json.loads
    monkeypatch.setattr(sec_edgar.json, "loads", lambda s: reads.append(1) or real(s))
    sec_edgar._cached_json("https://x", "a.json")          # warms the disk cache
    reads.clear()
    with su.ohlcv_scope():
        for _ in range(3):
            assert sec_edgar._cached_json("https://x", "a.json") == {"ok": 1}
    assert len(reads) == 1 and len(fetches) == 1


# --- quarantine extraction ------------------------------------------------------------------


class _LLM:
    model_name = "fake-model"

    def __init__(self):
        self.calls = 0

    def with_structured_output(self, schema):
        outer = self

        class Runnable:
            def invoke(self, prompt):
                outer.calls += 1
                return ExtractionBatch(items=[ExtractedItem(index=0, relevant=True, event_type="earnings",
                                                            direction="positive", magnitude="high")])
        return Runnable()


def _items(title="Apple beats"):
    return [NewsItem(title=title, publisher="Reuters", link="https://www.reuters.com/a")]


@pytest.mark.unit
def test_same_items_are_extracted_once_across_extractor_instances():
    llm = _LLM()
    with su.ohlcv_scope():
        a = QuarantineExtractor(llm).extract("AAPL", _items())
        b = QuarantineExtractor(llm).extract("AAPL", _items())
        QuarantineExtractor(llm).extract("AAPL", _items("Apple misses"))
    assert llm.calls == 2 and a == b and a[0]


@pytest.mark.unit
def test_failed_extraction_is_not_reused():
    class Flaky(_LLM):
        def with_structured_output(self, schema):
            outer = self

            class Runnable:
                def invoke(self, prompt):
                    outer.calls += 1
                    if outer.calls == 1:
                        raise RuntimeError("provider down")
                    return ExtractionBatch(items=[])
            return Runnable()

    llm = Flaky()
    with su.ohlcv_scope():
        assert QuarantineExtractor(llm).extract("AAPL", _items()) == ([], True)
        assert QuarantineExtractor(llm).extract("AAPL", _items()) == ([], False)
    assert llm.calls == 2


# --- run_memo -----------------------------------------------------------------------------------


@pytest.mark.unit
def test_a_slow_key_does_not_block_another_key():
    started, release = threading.Event(), threading.Event()

    def slow():
        started.set()
        release.wait(2)
        return "a"

    with su.ohlcv_scope():
        ctx_memo = su._memo.get()

        def worker():
            token = su._memo.set(ctx_memo)
            try:
                su.run_memo("A", slow)
            finally:
                su._memo.reset(token)

        t = threading.Thread(target=worker)
        t.start()
        started.wait(1)
        t0 = time.perf_counter()
        value, _ = su.run_memo("B", lambda: "b")
        elapsed = time.perf_counter() - t0
        release.set()
        t.join()
    assert value == "b" and elapsed < 0.5


@pytest.mark.unit
def test_run_memo_does_not_keep_failures():
    calls = []

    def flaky():
        calls.append(1)
        if len(calls) == 1:
            raise RuntimeError("boom")
        return "ok"

    with su.ohlcv_scope():
        with pytest.raises(RuntimeError):
            su.run_memo("k", flaky)
        assert su.run_memo("k", flaky)[0] == "ok"
        assert su.run_memo("k", flaky)[0] == "ok"
    assert len(calls) == 2
