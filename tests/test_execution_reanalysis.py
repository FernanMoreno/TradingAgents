"""Deterministic watch events enter the external operator review journal."""

import time

from tradingagents.execution.audit import AuditLog
from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.models import BrokerSnapshot, EquityMarketMark, MarketDataSnapshot
from tradingagents.execution.reanalysis import scan_gap_events, scan_sec_filings
from tradingagents.execution.store import ExecutionStore
from tradingagents.execution.watch import run_watch_pass

LISTING = {
    "AAPL": {
        "ticker": "AAPL",
        "isin": "US0378331005",
        "exchange_id": "XNAS",
        "currency": "USD",
        "data_symbol": "AAPL",
    }
}

BASE = {
    "limits": {
        "allocated_capital": 10_000,
        "max_position_pct": 10,
        "max_concentration_pct": 25,
        "max_daily_loss_pct": 2,
        "max_orders_per_day": 5,
        "price_band_pct": 1,
        "max_consecutive_failures": 3,
    },
    "universe": ["AAPL", "MSFT"],
    "sizing_mode": "table",
    "rating_weights": {"Buy": 1, "Overweight": 0.5, "Underweight": 0.5},
    "watch": {
        "enabled": True,
        "interval_seconds": 60,
        "max_quote_age_seconds": 90,
        "provider_timeout_seconds": 3,
        "failure_notification_threshold": 3,
        "event_reanalysis": {"enabled": True},
    },
}


def _config(universe=None):
    data = {**BASE, "watch": {**BASE["watch"]}}
    if universe is not None:
        data["universe"] = universe
    return ExecutionConfig.model_validate(data)


def _listing_map(tickers):
    return {
        ticker: {
            "ticker": ticker,
            "isin": "US0378331005" if ticker == "AAPL" else "US5949181045",
            "exchange_id": "XNAS",
            "currency": "USD",
            "data_symbol": ticker,
        }
        for ticker in tickers
    }


def _filing(accession, accepted_at):
    from tradingagents.dataflows.sec_edgar import SecFiling

    return SecFiling(
        accession=accession,
        form="8-K",
        filing_date="2026-10-08",
        accepted_at=accepted_at,
        item_codes=("2.02",),
        link="https://sec.test/filing.htm",
    )


def test_sec_filings_become_listing_scoped_deduplicated_review_events(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    armed_at = time.time()
    scan_sec_filings(
        _config(),
        store,
        audit,
        account_key="acct",
        mode="paper",
        positions={"AAPL": 3},
        position_instruments=LISTING,
        now=armed_at,
        session_date="2026-10-08",
        sec_fetcher=lambda *_args, **_kwargs: [],
    )

    observed_at = armed_at + 10
    calls = []

    def fetcher(ticker, *, after, max_age_seconds):
        calls.append((ticker, after, max_age_seconds))
        return [_filing("accession-1", armed_at + 5)]

    created = scan_sec_filings(
        _config(),
        store,
        audit,
        account_key="acct",
        mode="paper",
        positions={"AAPL": 3},
        position_instruments=LISTING,
        now=observed_at,
        session_date="2026-10-08",
        sec_fetcher=fetcher,
    )
    duplicate = scan_sec_filings(
        _config(),
        store,
        audit,
        account_key="acct",
        mode="paper",
        positions={"AAPL": 3},
        position_instruments=LISTING,
        now=observed_at + 1,
        session_date="2026-10-08",
        sec_fetcher=fetcher,
    )

    assert len(created) == 1 and duplicate == []
    assert calls == [("AAPL", armed_at, 60), ("AAPL", armed_at, 60)]
    [event] = store.list_review_events("acct", "paper", now=observed_at + 1)
    assert event["event_id"] == created[0]["event_id"]
    assert event["isin"] == "US0378331005" and event["exchange_id"] == "XNAS"
    assert "accession-1" in event["reason"]
    assert not any(item["type"] == "event_reanalysis_started" for item in audit.events())
    with store.read() as conn:
        assert conn.execute("SELECT COUNT(*) FROM reanalysis_jobs").fetchone()[0] == 0


def test_unresolved_position_identity_cannot_create_review_event(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    now = time.time()
    scan_sec_filings(
        _config(), store, audit, account_key="acct", mode="paper",
        positions={"AAPL": 1}, position_instruments={}, now=now - 10,
        session_date="2026-10-08", sec_fetcher=lambda *_args, **_kwargs: [],
    )
    scan_sec_filings(
        _config(),
        store,
        audit,
        account_key="acct",
        mode="paper",
        positions={"AAPL": 1},
        position_instruments={},
        now=now,
        session_date="2026-10-08",
        sec_fetcher=lambda *_args, **_kwargs: [_filing("accession-2", now - 1)],
    )

    assert store.list_review_events("acct", "paper", now=now + 10) == []
    assert any(
        event["type"] == "review_event_skipped"
        and event["payload"]["reason"] == "exact_listing_unavailable"
        for event in audit.events()
    )


def test_closed_market_watch_records_new_filings_without_graph_or_market_calls(
    tmp_path, monkeypatch,
):
    from tradingagents.dataflows.sec_edgar import SecFiling
    from tradingagents.execution import reanalysis

    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    now = time.time()
    snapshot = BrokerSnapshot(
        cash=1000,
        equity=1000,
        positions={"AAPL": 2},
        position_values={},
        position_instruments=LISTING,
        open_orders=[],
        market_open=False,
        account_mode="paper",
        account_key="acct",
        observed_at=now - 1,
    )

    class Broker:
        mode = "paper"
        account_key = "acct"

        def snapshot(self):
            return snapshot

    class Markets:
        def fetch(self, *args, **kwargs):
            raise AssertionError("closed market must not request quote data")

    calls = []

    def fetcher(ticker, *, after, max_age_seconds):
        calls.append((ticker, after, max_age_seconds))
        return [SecFiling(
            accession="accession-3",
            form="8-K",
            filing_date="2026-10-08",
            accepted_at=now + 5,
            item_codes=("2.02",),
            link="https://sec.test/a.htm",
        )]

    monkeypatch.setattr(reanalysis, "fetch_recent_8k_filings", fetcher)
    broker = Broker()
    result = run_watch_pass(_config(), broker, Markets(), store, audit, now=now)

    assert result.reason == "market_closed"
    assert calls == [("AAPL", now, 60)]
    assert store.list_review_events("acct", "paper", now=now + 10) == []
    result = run_watch_pass(_config(), broker, Markets(), store, audit, now=now + 10)
    [event] = store.list_review_events("acct", "paper", now=now + 10)
    assert result.reason == "market_closed" and "accession-3" in event["reason"]
    assert len([item for item in audit.events() if item["type"] == "review_event_created"]) == 1


def test_gap_writes_one_exact_listing_review_event_and_deduplicates(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    now = time.time()
    mark = EquityMarketMark(
        symbol="AAPL",
        bid=104.1,
        ask=104.1,
        observed_at=now - 1,
        previous_close=100,
        source="fake",
    )

    args = {
        "config": _config(["AAPL"]),
        "store": store,
        "audit": audit,
        "account_key": "acct",
        "mode": "paper",
        "positions": {"AAPL": 1},
        "position_instruments": LISTING,
        "market_snapshot": MarketDataSnapshot(quotes={"AAPL": mark}),
        "now": now,
        "session_date": "2026-10-08",
    }
    first = scan_gap_events(**args)
    second = scan_gap_events(**{**args, "now": now + 1})

    assert len(first) == 1 and second == []
    [event] = store.list_review_events("acct", "paper", now=now + 1)
    assert event["event_id"] == first[0]["event_id"]
    assert event["isin"] == "US0378331005"
    assert "+4.10%" in event["reason"]
    assert not any(item["type"] == "event_trigger" for item in audit.events())


def test_gap_without_exact_listing_is_skipped(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    now = time.time()
    mark = EquityMarketMark(
        symbol="AAPL", bid=106, ask=106, observed_at=now - 1,
        previous_close=100, source="fake",
    )

    result = scan_gap_events(
        _config(["AAPL"]), store, audit, account_key="acct", mode="paper",
        positions={"AAPL": 1}, position_instruments={},
        market_snapshot=MarketDataSnapshot(quotes={"AAPL": mark}),
        now=now, session_date="2026-10-08",
    )

    assert result == []
    assert store.list_review_events("acct", "paper", now=now + 1) == []
