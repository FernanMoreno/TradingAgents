"""Event source evaluation is deterministic, bounded to held universe names, and offline-testable."""

import time

from tradingagents.execution.audit import AuditLog
from tradingagents.execution.config import ExecutionConfig
from tradingagents.execution.models import BrokerSnapshot, EquityMarketMark, MarketDataSnapshot
from tradingagents.execution.reanalysis import scan_sec_filings
from tradingagents.execution.store import ExecutionStore
from tradingagents.execution.watch import run_watch_pass

BASE = {
    "limits": {
        "allocated_capital": 10_000, "max_position_pct": 10,
        "max_concentration_pct": 25, "max_daily_loss_pct": 2,
        "max_orders_per_day": 5, "price_band_pct": 1,
        "max_consecutive_failures": 3,
    },
    "universe": ["AAPL", "MSFT"], "sizing_mode": "table",
    "rating_weights": {"Buy": 1, "Overweight": 0.5, "Underweight": 0.5},
    "budget": {"max_analyses_per_day": 24},
    "watch": {
        "enabled": True, "interval_seconds": 60, "max_quote_age_seconds": 90,
        "provider_timeout_seconds": 3, "failure_notification_threshold": 3,
        "event_reanalysis": {"enabled": True},
    },
}


def _config(universe=None):
    data = dict(BASE)
    if universe is not None:
        data["universe"] = universe
    return ExecutionConfig.model_validate(data)


def _filing(accession, accepted_at):
    from tradingagents.dataflows.sec_edgar import SecFiling

    return SecFiling(accession=accession, form="8-K", filing_date="2026-10-08",
                     accepted_at=accepted_at, item_codes=("2.02",),
                     link="https://sec.test/filing.htm")


def test_first_pass_arms_baseline_and_later_scan_only_enqueues_new_held_universe_filings(
        tmp_path, monkeypatch):
    from tradingagents.graph import trading_graph

    monkeypatch.setattr(trading_graph, "TradingAgentsGraph",
                        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("LLM graph used")))
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    calls = []
    base_at = time.time()

    def fetcher(ticker, *, after, max_age_seconds):
        calls.append((ticker, after, max_age_seconds))
        return [_filing("old-accession", base_at - 1)]

    first = scan_sec_filings(
        _config(), store, audit, account_key="acct", mode="paper",
        positions={"AAPL": 3, "MSFT": 0, "NVDA": 1}, now=base_at,
        session_date="2026-10-08", sec_fetcher=fetcher,
    )

    assert first == []
    assert [item[0] for item in calls] == ["AAPL"]
    armed = [event for event in audit.events() if event["type"] == "event_reanalysis_armed"]
    assert len(armed) == 1 and armed[0]["payload"]["armed_at"] == base_at
    assert store.get_reanalysis_job("missing") is None

    fresh_at = base_at + 5
    fetcher2_calls = []

    def fetcher2(ticker, *, after, max_age_seconds):
        fetcher2_calls.append((ticker, after, max_age_seconds))
        return [_filing("new-accession", fresh_at)]

    created = scan_sec_filings(
        _config(), store, audit, account_key="acct", mode="paper",
        positions={"AAPL": 3, "MSFT": 0, "NVDA": 1}, now=fresh_at + 1,
        session_date="2026-10-08", sec_fetcher=fetcher2,
    )

    assert len(created) == 1 and created[0]["outcome"] == "queued"
    assert fetcher2_calls == [("AAPL", base_at, 60)]
    job = store.get_reanalysis_job(created[0]["job_id"])
    assert job["ticker"] == "AAPL" and job["state"] == "queued"
    assert len(job["trigger_ids"]) == 1
    trigger_events = [event for event in audit.events() if event["type"] == "event_trigger"]
    assert len(trigger_events) == 1
    assert trigger_events[0]["payload"]["source_id"] == "new-accession"


def test_latest_analysis_start_is_the_filing_cutoff_and_source_outage_is_nonfatal(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    audit.append("analysis_started", {"ticker": "AAPL"})
    analysis_at = audit.events()[-1]["at"]
    observed = analysis_at + 10
    received = []

    def fetcher(_ticker, *, after, max_age_seconds):
        received.append(after)
        return [_filing("before-analysis", analysis_at - 1),
                _filing("after-analysis", analysis_at + 1)]

    result = scan_sec_filings(
        _config(), store, audit, account_key="acct", mode="paper",
        positions={"AAPL": 1}, now=observed, session_date="2026-10-08",
        sec_fetcher=fetcher,
    )

    assert received == [analysis_at]
    assert len(result) == 1
    assert store.get_reanalysis_job(result[0]["job_id"])["trigger_ids"]

    def broken(_ticker, *, after, max_age_seconds):
        raise ConnectionError("fake SEC outage")

    scan_sec_filings(
        _config(), store, audit, account_key="acct", mode="paper",
        positions={"AAPL": 1}, now=observed + 1, session_date="2026-10-08",
        sec_fetcher=broken,
    )
    assert any(event["type"] == "event_trigger_source_failed"
               and event["payload"]["error_class"] == "ConnectionError"
               for event in audit.events())


def test_closed_market_watch_still_scans_and_queues_filings_without_market_or_graph_calls(
        tmp_path, monkeypatch):
    from tradingagents.dataflows.sec_edgar import SecFiling
    from tradingagents.execution import reanalysis
    from tradingagents.graph import trading_graph

    monkeypatch.setattr(trading_graph, "TradingAgentsGraph",
                        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("LLM graph used")))
    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    base_at = time.time()
    snapshot = BrokerSnapshot(
        cash=1000, equity=1000, positions={"AAPL": 2}, position_values={},
        open_orders=[], market_open=False, account_mode="paper", account_key="acct",
        observed_at=base_at - 1,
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
            accession="0000320193-26-000301", form="8-K", filing_date="2026-10-08",
            accepted_at=base_at + 5, item_codes=("2.02",), link="https://sec.test/a.htm",
        )]

    monkeypatch.setattr(reanalysis, "fetch_recent_8k_filings", fetcher)
    broker = Broker()
    markets = Markets()
    config = _config()
    first = run_watch_pass(config, broker, markets, store, audit, now=base_at)
    second = run_watch_pass(config, broker, markets, store, audit, now=base_at + 10)

    assert first.reason == second.reason == "market_closed"
    assert calls == [("AAPL", base_at, 60), ("AAPL", base_at, 60)]
    triggers = [event for event in audit.events() if event["type"] == "event_trigger"]
    assert len(triggers) == 1 and triggers[0]["payload"]["outcome"] == "queued"
    with store.connect() as conn:
        jobs = conn.execute("SELECT ticker, state FROM reanalysis_jobs").fetchall()
    assert [(job["ticker"], job["state"]) for job in jobs] == [("AAPL", "queued")]


def test_gap_uses_midpoint_strict_absolute_threshold_and_session_source(tmp_path):
    from tradingagents.execution.reanalysis import scan_gap_events

    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    now = time.time()
    marks = {
        "AAPL": EquityMarketMark(symbol="AAPL", bid=104.1, ask=104.1,
                                 observed_at=now - 1, previous_close=100,
                                 source="fake"),
        "MSFT": EquityMarketMark(symbol="MSFT", bid=103.999, ask=104.001,
                                 observed_at=now - 1, previous_close=100,
                                 source="fake"),
    }

    results = scan_gap_events(
        _config(["AAPL", "MSFT"]), store, audit, account_key="acct", mode="paper",
        positions={"AAPL": 1, "MSFT": 1},
        market_snapshot=MarketDataSnapshot(quotes=marks), now=now,
        session_date="2026-10-08",
    )

    assert len(results) == 1 and results[0]["outcome"] == "queued"
    [trigger] = [event for event in audit.events() if event["type"] == "event_trigger"]
    assert trigger["payload"]["ticker"] == "AAPL"
    assert trigger["payload"]["source_id"] == "AAPL:2026-10-08"
    assert trigger["payload"]["midpoint"] == 104.1
    assert trigger["payload"]["move_pct"] > 4
    [equal_threshold] = [event for event in audit.events()
                         if event["type"] == "event_trigger_skipped"]
    assert equal_threshold["payload"]["ticker"] == "MSFT"
    assert equal_threshold["payload"]["reason"] == "below_gap_threshold"


def test_gap_skips_missing_stale_future_and_invalid_marks_without_suppressing_valid_tickers(
        tmp_path):
    from tradingagents.execution.reanalysis import scan_gap_events

    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    now = time.time()
    positions = dict.fromkeys(("AAPL", "MSFT", "NVDA", "GOOG", "AMZN", "TSLA"), 1)
    marks = {
        "AAPL": EquityMarketMark(symbol="AAPL", bid=106, ask=106,
                                 observed_at=now - 1, previous_close=None, source="fake"),
        "MSFT": EquityMarketMark(symbol="MSFT", bid=106, ask=106,
                                 observed_at=now - 1000, previous_close=100, source="fake"),
        "NVDA": EquityMarketMark(symbol="NVDA", bid=106, ask=106,
                                 observed_at=now + 1, previous_close=100, source="fake"),
        "GOOG": EquityMarketMark(symbol="GOOG", bid=106, ask=106,
                                 observed_at=now - 1, previous_close=100, source="fake"),
        "AMZN": EquityMarketMark.model_construct(
            symbol="AMZN", bid=float("nan"), ask=106, observed_at=now - 1,
            previous_close=100, source="fake",
        ),
    }
    cfg = _config(list(positions))
    cfg.watch.max_quote_age_seconds = 90

    results = scan_gap_events(
        cfg, store, audit, account_key="acct", mode="paper", positions=positions,
        market_snapshot=MarketDataSnapshot.model_construct(quotes=marks, errors={}),
        now=now, session_date="2026-10-08",
    )

    assert [item["ticker"] for item in results] == ["GOOG"]
    skipped = {event["payload"]["ticker"]: event["payload"]["reason"]
               for event in audit.events() if event["type"] == "event_trigger_skipped"}
    assert skipped == {
        "AAPL": "previous_close_missing", "MSFT": "stale_quote",
        "NVDA": "future_quote", "AMZN": "invalid_quote", "TSLA": "quote_missing",
    }


def test_gap_merges_into_active_job_during_cooldown_and_keeps_other_symbols_independent(
        tmp_path):
    from tradingagents.execution.budget import new_york_session_date
    from tradingagents.execution.reanalysis import scan_gap_events

    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    now = time.time()
    session_date = new_york_session_date(now)
    queued = store.enqueue_event_trigger(
        account_key="acct", mode="paper", ticker="AAPL", kind="sec_8k",
        source_id="recent-filing", event_at=now - 10, observed_at=now - 10,
        observed_session_date=session_date, details={"form": "8-K"},
    )
    claim = store.claim_reanalysis(
        "acct", "paper", now=now - 9, lease_seconds=60,
        execution_session_date=session_date, trade_date=session_date,
    )
    assert claim is not None
    assert store.mark_reanalysis_started(
        claim["job_id"], claim["claim_id"], at=now - 8,
    )
    marks = {
        symbol: EquityMarketMark(symbol=symbol, bid=106, ask=106,
                                 observed_at=now - 1, previous_close=100, source="fake")
        for symbol in ("AAPL", "MSFT")
    }

    results = scan_gap_events(
        _config(["AAPL", "MSFT"]), store, audit, account_key="acct", mode="paper",
        positions={"AAPL": 1, "MSFT": 1},
        market_snapshot=MarketDataSnapshot(quotes=marks), now=now,
        session_date=session_date,
    )

    assert [(item["ticker"], item["outcome"]) for item in results] == [
        ("AAPL", "merged"), ("MSFT", "queued"),
    ]
    assert results[0]["job_id"] == queued["job_id"]
    outcomes = {(event["payload"]["ticker"], event["payload"]["outcome"])
                for event in audit.events() if event["type"] == "event_trigger"}
    assert ("AAPL", "merged") in outcomes and ("MSFT", "queued") in outcomes


def test_gap_cooldown_is_measured_from_analysis_start_not_trigger_detection(tmp_path):
    from tradingagents.execution.budget import new_york_session_date
    from tradingagents.execution.reanalysis import scan_gap_events

    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    now = time.time()
    session_date = new_york_session_date(now)
    queued = store.enqueue_event_trigger(
        account_key="acct", mode="paper", ticker="AAPL", kind="sec_8k",
        source_id="old-filing", event_at=now - 5 * 3600, observed_at=now - 5 * 3600,
        observed_session_date=session_date, details={"form": "8-K"},
    )
    claim = store.claim_reanalysis(
        "acct", "paper", now=now - 11, lease_seconds=60,
        execution_session_date=session_date, trade_date=session_date,
    )
    assert claim is not None
    assert store.mark_reanalysis_started(
        claim["job_id"], claim["claim_id"], at=now - 10,
    )
    assert store.complete_reanalysis(
        claim["job_id"], claim["claim_id"], result="completed",
        at=now - 9, intent_id=None,
    )
    mark = EquityMarketMark(symbol="AAPL", bid=106, ask=106, observed_at=now - 1,
                            previous_close=100, source="fake")

    results = scan_gap_events(
        _config(["AAPL"]), store, audit, account_key="acct", mode="paper",
        positions={"AAPL": 1}, market_snapshot=MarketDataSnapshot(quotes={"AAPL": mark}),
        now=now, session_date=session_date,
    )

    assert results == []
    [trigger] = [event for event in audit.events() if event["type"] == "event_trigger"]
    assert trigger["payload"]["outcome"] == "cooldown"
    assert store.get_reanalysis_job(queued["job_id"])["state"] == "completed"


def test_open_market_watch_reuses_its_validated_snapshot_for_gap_detection(
        tmp_path, monkeypatch):
    from tradingagents.execution import reanalysis

    store = ExecutionStore(tmp_path / "state.db")
    audit = AuditLog(store)
    now = time.time()
    snapshot = BrokerSnapshot(
        cash=1000, equity=1106, positions={"AAPL": 1}, position_values={"AAPL": 106},
        position_avg_prices={"AAPL": 100}, open_orders=[], market_open=True,
        account_mode="paper", account_key="acct", observed_at=now - 1,
    )
    mark = EquityMarketMark(symbol="AAPL", bid=106, ask=106,
                            observed_at=now - 1, previous_close=100, source="fake")

    class Broker:
        mode = "paper"
        account_key = "acct"

        def snapshot(self):
            return snapshot

    class Markets:
        def fetch(self, symbols, **kwargs):
            assert symbols == ["AAPL"]
            return MarketDataSnapshot(quotes={"AAPL": mark})

    monkeypatch.setattr(reanalysis, "fetch_recent_8k_filings", lambda *a, **kw: [])
    result = run_watch_pass(
        _config(), Broker(), Markets(), store, audit, now=now,
    )

    assert result.status == "ok"
    [trigger] = [event for event in audit.events() if event["type"] == "event_trigger"]
    assert trigger["payload"]["kind"] == "gap"
    assert trigger["payload"]["source_id"].startswith("AAPL:")
