import asyncio
import json
import socket
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from tradingagents.simulated_traderepublic_service import SimulatedTradeRepublicService
from tradingagents.traderepublic_mcp_server import create_server
from tradingagents.traderepublic_sim_mcp_server import create_simulation_server

_ISIN = "ZZ0000000008"


class StubService:
    def account_snapshot(self):
        return {"source": "trade_republic", "positions": []}

    def watchlists(self):
        return []

    def search(self, query, **kwargs):
        return []

    def instrument(self, isin, exchange_id=None):
        return {"isin": isin, "exchange_id": exchange_id}

    def quote(self, isin, exchange_id=None):
        return {"source": "trade_republic", "instrument": {"isin": isin}}

    def candles(self, isin, **kwargs):
        return {"source": "trade_republic", "candles": []}

    def analyze(self, isin, indicators, **kwargs):
        return {"source": "trade_republic", "indicators": {}}

    def orders(self, **kwargs):
        return []

    def preview_order(self, **kwargs):
        return {"gate": {"ok": True}}

    def request_order(self, **kwargs):
        return {"state": "pending_approval", "intent_id": "intent-test"}

    def request_cancel_order(self, order_id):
        return {"state": "pending_approval", "request_id": "cancel-test", "order_id": order_id}


def _scenario(tmp_path: Path, *, cash=1000, positions=None):
    (tmp_path / "candles.csv").write_text(
        "timestamp,open,high,low,close,volume\n"
        "2026-01-06,10,11,9,10,1000\n"
        "2026-01-07,11,12,10,11,1000\n"
        "2026-01-08,12,13,11,12,1000\n"
        "2026-01-09,13,14,12,13,1000\n",
        encoding="utf-8",
    )
    raw = {
        "schema_version": 1,
        "name": "local-tr-mcp-test",
        "currency": "EUR",
        "initial_cash": cash,
        "initial_positions": positions if positions is not None else {"DEMO": 2},
        "initial_prices": {"DEMO": 10},
        "instruments": {
            "DEMO": {
                "candles": "candles.csv",
                "currency": "EUR",
                "favorite": True,
                "isin": _ISIN,
                "exchange_id": "LSX",
                "ticker": "DEMO",
                "name": "Synthetic Demo Instrument",
                "asset_type": "stock",
                "data_symbol": "DEMO",
            }
        },
        "strategy": {"type": "sma_crossover", "fast_window": 2, "slow_window": 3, "quantity": 1},
        "fill_model": {
            "version": 1,
            "commission_fixed": 1,
            "commission_bps": 10,
            "spread_bps": 20,
            "slippage_bps": 5,
            "max_participation_pct": 1,
            "max_wait_bars": 3,
        },
    }
    scenario = tmp_path / "scenario.json"
    scenario.write_text(json.dumps(raw), encoding="utf-8")
    return scenario


def _amount(account, field="available_cash"):
    return float(account[field]["amount"])


def test_simulated_service_reads_local_identity_candles_account_and_favorites(tmp_path):
    scenario = _scenario(tmp_path)
    service = SimulatedTradeRepublicService(scenario)

    account = service.account_snapshot()
    assert account["source"] == "simulation"
    assert _amount(account) == 1000
    assert account["positions"][0]["instrument"]["isin"] == _ISIN
    assert account["positions"][0]["quantity"] == "2"

    watchlists = service.watchlists()
    assert watchlists[0]["items"][0]["name"] == "Synthetic Demo Instrument"
    assert service.search("demo")[0]["isin"] == _ISIN
    assert service.instrument(_ISIN, "LSX")["ticker"] == "DEMO"

    quote = service.quote(_ISIN, "LSX")
    assert quote["source"] == "simulation"
    assert quote["last"] == "13"
    assert quote["observed_at"].startswith("2026-01-09")
    candles = service.candles(_ISIN, range_="1y", exchange_id="LSX")
    assert candles["source"] == "simulation"
    assert candles["count"] == 4
    indicators = service.analyze(_ISIN, ["close_10_ema"], range_="1y", exchange_id="LSX")
    assert indicators["source"] == "simulation"


def test_time_stepped_service_hides_future_candles_and_quotes(tmp_path):
    service = SimulatedTradeRepublicService(
        _scenario(tmp_path), blind=True, as_of="2026-01-07", defer_fills=True
    )

    quote = service.quote(_ISIN, "LSX")
    candles = service.candles(_ISIN, range_="max", exchange_id="LSX")

    assert quote["last"] == "11"
    assert quote["observed_at"].startswith("2026-01-07")
    assert candles["count"] == 2
    assert candles["as_of"].startswith("2026-01-07")
    assert all(row["timestamp"].startswith(("2026-01-06", "2026-01-07"))
               for row in candles["candles"])


def test_time_stepped_service_accepts_five_year_range_and_reports_coverage(tmp_path):
    service = SimulatedTradeRepublicService(
        _scenario(tmp_path), blind=True, as_of="2026-01-08", defer_fills=True
    )

    candles = service.candles(_ISIN, range_="5y", exchange_id="LSX")
    indicators = service.analyze(_ISIN, ["close_10_ema"], range_="5y", exchange_id="LSX")

    assert candles["count"] == 3
    assert candles["requested_range"] == "5y"
    assert candles["first_timestamp"].startswith("2026-01-06")
    assert indicators["candle_count"] == 3
    assert indicators["requested_range"] == "5y"


def test_research_bundle_can_omit_raw_history_and_repeated_portfolio_context(tmp_path):
    service = SimulatedTradeRepublicService(
        _scenario(tmp_path), blind=True, as_of="2026-01-09T00:00:00Z"
    )

    result = service.research_bundle(
        _ISIN,
        "LSX",
        range_="1y",
        indicators=["rsi"],
        include_history=False,
        include_portfolio_context=False,
    )

    assert result["candidate"]["history"] == []
    assert result["candidate"]["history_included"] is False
    assert result["candidate"]["indicators"]["candle_count"] == 4
    assert result["portfolio_context_included"] is False
    assert result["account_context"] == {}
    assert result["favorites_context"] == []


def test_research_bundle_reuses_one_selected_candle_series(tmp_path):
    service = SimulatedTradeRepublicService(
        _scenario(tmp_path), blind=True, as_of="2026-01-09T00:00:00Z"
    )
    select = service._selected_candles
    calls = 0

    def counted_select(instrument, range_):
        nonlocal calls
        calls += 1
        return select(instrument, range_)

    service._selected_candles = counted_select
    service.research_bundle(_ISIN, "LSX", range_="1y", indicators=["rsi"])

    assert calls == 1


def test_five_year_compact_bundle_stays_below_ten_percent_of_full_payload(tmp_path):
    scenario = _scenario(tmp_path)
    first = datetime(2021, 1, 1)
    rows = ["timestamp,open,high,low,close,volume"]
    date = first
    index = 0
    while index < 1300:
        if date.weekday() < 5:
            close = 10 + index * 0.01
            rows.append(
                f"{date.date()},{close - 0.1},{close + 0.5},{close - 0.5},{close},1000"
            )
            index += 1
        date += timedelta(days=1)
    (tmp_path / "candles.csv").write_text("\n".join(rows) + "\n", encoding="utf-8")
    service = SimulatedTradeRepublicService(
        scenario, blind=True, as_of="2026-01-09T00:00:00Z"
    )

    full = service.research_bundle(_ISIN, "LSX", range_="5y", indicators=["rsi", "macd"])
    compact = service.research_bundle(
        _ISIN, "LSX", range_="5y", indicators=["rsi", "macd"],
        include_history=False, include_portfolio_context=False,
    )
    full_size = len(json.dumps(full, separators=(",", ":"), ensure_ascii=False))
    compact_size = len(json.dumps(compact, separators=(",", ":"), ensure_ascii=False))

    assert len(full["candidate"]["history"]) >= 1000
    assert compact["candidate"]["history"] == []
    assert compact["candidate"]["indicators"]["candle_count"] == len(
        full["candidate"]["history"]
    )
    assert compact_size <= full_size * 0.1


def test_time_stepped_research_excludes_future_retrieval_and_current_snapshots(tmp_path):
    scenario = _scenario(tmp_path)
    config = json.loads(scenario.read_text(encoding="utf-8"))
    config["research"] = {"items": [
        {
            "kind": "news", "provider": "fixture", "instrument_isin": _ISIN,
            "published_at": "2026-01-07T08:00:00Z", "retrieved_at": "2026-01-07T08:05:00Z",
            "title": "Demo earnings outlook", "summary": "The outlook improved.",
            "vintage": "point_in_time",
        },
        {
            "kind": "news", "provider": "fixture", "instrument_isin": _ISIN,
            "published_at": "2026-01-07T08:00:00Z", "retrieved_at": "2026-01-08T08:05:00Z",
            "title": "Demo earnings leak", "summary": "Retrieved later.",
            "vintage": "point_in_time",
        },
        {
            "kind": "filing", "provider": "SEC", "instrument_isin": _ISIN,
            "published_at": "2026-01-07T08:00:00Z", "retrieved_at": "2026-01-07T08:05:00Z",
            "title": "Quarterly filing", "vintage": "point_in_time",
        },
        {
            "kind": "fundamental", "provider": "fixture", "instrument_isin": _ISIN,
            "observed_at": "2026-01-07T08:00:00Z", "retrieved_at": "2026-01-07T08:05:00Z",
            "title": "Revenue", "payload": {"revenue": 100}, "vintage": "point_in_time",
        },
        {
            "kind": "news", "provider": "fixture", "instrument_isin": _ISIN,
            "published_at": "2026-01-07T08:00:00Z", "retrieved_at": "2026-01-07T08:05:00Z",
            "title": "Demo current rumor", "vintage": "current_snapshot",
        },
    ]}
    scenario.write_text(json.dumps(config), encoding="utf-8")
    service = SimulatedTradeRepublicService(
        scenario, blind=True, as_of="2026-01-07T23:59:59Z"
    )

    news = service.research_news(
        query="demo earnings", start_date="2026-01-01", end_date="2026-01-09",
        isin=_ISIN, exchange_id="LSX",
    )
    context = service.company_context(
        _ISIN, "LSX", as_of="2026-01-09", lookback_days=30,
    )

    assert [item["title"] for item in news["items"]] == ["Demo earnings outlook"]
    assert news["requested_window"]["to"] == "2026-01-07"
    assert context["as_of"].startswith("2026-01-07")
    assert context["profile"]["vintage"] == "point_in_time"
    assert len(context["filings"]["items"]) == 1
    facts = json.loads(context["profile"]["content"])
    assert len(facts) == 1
    assert facts[0]["payload"]["revenue"] == 100


def test_deferred_order_is_written_to_private_log_and_restored(tmp_path):
    scenario = _scenario(tmp_path)
    log_path = tmp_path / "private" / "orders.json"
    service = SimulatedTradeRepublicService(
        scenario, blind=True, as_of="2026-01-07", defer_fills=True,
        order_log_path=log_path,
    )
    result = service.request_order(
        isin=_ISIN, exchange_id="LSX", side="buy", quantity=1, order_type="market",
    )
    records = json.loads(log_path.read_text(encoding="utf-8"))
    restored = SimulatedTradeRepublicService(
        scenario, blind=True, as_of="2026-01-08", defer_fills=True,
        portfolio_state={
            "cash": "1000", "positions": {}, "average_cost": {}, "orders": records,
            "next_order_number": 2,
        },
    )

    assert result["state"] == "open"
    assert records[0]["created_timestamp"].startswith("2026-01-07")
    assert restored.orders()[0]["order_id"] == records[0]["order_id"]
    assert _amount(restored.account_snapshot(), "total_cash") == 1000
    assert _amount(restored.account_snapshot()) < 1000


def test_time_stepped_order_is_staged_without_same_candle_fill(tmp_path):
    service = SimulatedTradeRepublicService(
        _scenario(tmp_path), blind=True, as_of="2026-01-07", defer_fills=True
    )
    request = {
        "isin": _ISIN,
        "exchange_id": "LSX",
        "side": "buy",
        "quantity": 1,
        "order_type": "market",
    }

    result = service.request_order(**request)

    assert result["state"] == "open"
    assert result["filled_quantity"] == 0
    assert service.orders(include_terminated=True)[0]["status"] == "open"
    assert _amount(service.account_snapshot(), "total_cash") == 1000
    assert _amount(service.account_snapshot()) < 1000
    assert service.orders(include_terminated=True)[0]["filled_quantity"] == "0"


def test_simulated_cancel_preserves_partial_fill_and_only_changes_local_order(tmp_path):
    scenario = _scenario(tmp_path)
    config = json.loads(scenario.read_text(encoding="utf-8"))
    config["fill_model"]["max_participation_pct"] = 0.01
    scenario.write_text(json.dumps(config), encoding="utf-8")
    service = SimulatedTradeRepublicService(
        scenario, blind=True, defer_fills=False,
    )
    submitted = service.request_order(
        isin=_ISIN, exchange_id="LSX", side="buy", quantity=15, order_type="market",
    )
    before = service.account_snapshot()

    order_id = service.orders(include_terminated=True)[0]["order_id"]
    result = service.request_cancel_order(order_id)

    assert submitted["state"] == "partially_filled"
    assert result["state"] == "canceled"
    assert result["filled_quantity"] == 10
    assert result["mode"] == "live"
    assert result["status_after"] == "canceled"
    assert "requested_at" in result and "expires_at" in result
    assert result["replacement_allowed"] is True
    assert service.orders(include_terminated=True)[0]["status"] == "canceled"
    assert service.account_snapshot()["positions"] == before["positions"]
    assert service.account_snapshot()["total_cash"] == before["total_cash"]
    assert "simulation" not in json.dumps(result).lower()
    assert "sim-" not in json.dumps(result).lower()


def test_market_order_updates_only_the_simulated_account_and_order_list(tmp_path):
    service = SimulatedTradeRepublicService(_scenario(tmp_path))
    preview = service.preview_order(
        isin=_ISIN,
        exchange_id="LSX",
        side="buy",
        quantity=2,
        order_type="market",
    )
    assert preview["gate"]["ok"] is True

    result = service.request_order(
        isin=_ISIN,
        exchange_id="LSX",
        side="buy",
        quantity=2,
        order_type="market",
    )
    assert result["state"] == "filled"
    assert result["simulated"] is True
    assert "approve" not in result.get("approval", "").lower()
    assert result["filled_quantity"] == 2

    account = service.account_snapshot()
    assert _amount(account) < 1000
    assert account["positions"][0]["quantity"] == "4"
    orders = service.orders(include_terminated=True)
    assert len(orders) == 1
    assert orders[0]["status"] == "filled"


def test_market_order_can_partially_fill_and_reserves_the_remainder(tmp_path):
    scenario = _scenario(tmp_path)
    config = json.loads(scenario.read_text(encoding="utf-8"))
    config["fill_model"]["max_participation_pct"] = 0.01
    scenario.write_text(json.dumps(config), encoding="utf-8")
    service = SimulatedTradeRepublicService(scenario)

    result = service.request_order(
        isin=_ISIN,
        exchange_id="LSX",
        side="buy",
        quantity=15,
        order_type="market",
    )

    assert result["state"] == "partially_filled"
    assert result["filled_quantity"] == 10
    assert service.orders(include_terminated=False)[0]["status"] == "partially_filled"
    account = service.account_snapshot()
    assert account["positions"][0]["quantity"] == "12"
    assert _amount(account) < _amount(account, "total_cash")


def test_repeated_identical_order_calls_create_distinct_orders_without_idempotency_key(tmp_path):
    service = SimulatedTradeRepublicService(_scenario(tmp_path))
    request = {
        "isin": _ISIN,
        "exchange_id": "LSX",
        "side": "buy",
        "quantity": 1,
        "order_type": "market",
    }

    first = service.request_order(**request)
    second = service.request_order(**request)
    orders = service.orders(include_terminated=True)

    assert first["state"] == second["state"] == "filled"
    assert len(orders) == 2
    assert orders[0]["order_id"] != orders[1]["order_id"]


def test_invalid_and_unaffordable_orders_do_not_mutate_simulated_state(tmp_path):
    service = SimulatedTradeRepublicService(_scenario(tmp_path, cash=100))
    before = service.account_snapshot()
    rejected = service.request_order(
        isin=_ISIN,
        exchange_id="LSX",
        side="buy",
        quantity=20,
        order_type="market",
    )
    assert rejected["state"] == "rejected_by_gate"
    assert rejected["reason"] == "insufficient_cash"
    assert service.account_snapshot() == before
    assert service.orders(include_terminated=True) == []

    oversized_sell = service.request_order(
        isin=_ISIN,
        exchange_id="LSX",
        side="sell",
        quantity=3,
        order_type="market",
    )
    assert oversized_sell["state"] == "rejected_by_gate"
    assert service.account_snapshot() == before


def test_unmarketable_limit_stays_open_and_reserves_cash_without_filling(tmp_path):
    service = SimulatedTradeRepublicService(_scenario(tmp_path))
    before = service.account_snapshot()
    result = service.request_order(
        isin=_ISIN,
        exchange_id="LSX",
        side="buy",
        quantity=1,
        order_type="limit",
        limit_price=10,
    )
    assert result["state"] == "open"
    assert result["filled_quantity"] == 0
    after = service.account_snapshot()
    assert _amount(after, "total_cash") == _amount(before, "total_cash")
    assert _amount(after) < _amount(before)
    assert after["positions"] == before["positions"]
    assert service.orders(include_terminated=False)[0]["status"] == "open"


def test_concurrent_market_buys_are_atomic_under_cash_limit(tmp_path):
    service = SimulatedTradeRepublicService(_scenario(tmp_path, cash=1000, positions={}))

    def buy():
        return service.request_order(
            isin=_ISIN,
            exchange_id="LSX",
            side="buy",
            quantity=45,
            order_type="market",
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(lambda _index: buy(), range(2)))

    assert sorted(result["state"] for result in results) == ["filled", "rejected_by_gate"]
    account = service.account_snapshot()
    assert _amount(account) >= 0
    assert account["positions"][0]["quantity"] == "45"


def test_new_service_process_resets_from_the_original_scenario(tmp_path):
    scenario = _scenario(tmp_path)
    first = SimulatedTradeRepublicService(scenario)
    first.request_order(
        isin=_ISIN,
        exchange_id="LSX",
        side="buy",
        quantity=1,
        order_type="market",
    )
    second = SimulatedTradeRepublicService(scenario)
    account = second.account_snapshot()
    assert _amount(account) == 1000
    assert account["positions"][0]["quantity"] == "2"
    assert second.orders(include_terminated=True) == []


def test_fastmcp_exposes_same_tools_and_runs_all_tools_without_network(tmp_path, monkeypatch):
    scenario = _scenario(tmp_path)
    live = create_server(StubService())
    simulated = create_simulation_server(
        scenario, decision_journal_path=tmp_path / "decision-journal.json"
    )
    blind = create_simulation_server(scenario, blind=True)

    def deny_network(*_args, **_kwargs):
        raise AssertionError("simulation MCP must not open a network connection")

    monkeypatch.setattr(socket, "create_connection", deny_network)
    monkeypatch.setattr(socket.socket, "connect", deny_network)

    async def inspect_servers():
        async def call(name, arguments):
            content, structured = await simulated.call_tool(name, arguments)
            assert structured is not None, f"{name} returned no structured result: {content}"
            return structured

        live_tools = {item.name: item for item in await live.list_tools()}
        simulated_tools = {item.name: item for item in await simulated.list_tools()}
        blind_tools = {item.name: item for item in await blind.list_tools()}
        assert (
            set(live_tools)
            == set(simulated_tools)
            == {
                "tr_account_snapshot",
                "tr_watchlists",
                "tr_search",
                "tr_instrument",
                "tr_quote",
                "tr_candles",
                "tr_analyze",
                "tr_research_news",
                "tr_company_context",
                "tr_research_bundle",
                "tr_orders",
                "tr_preview_order",
                "tr_request_order",
                "tr_request_cancel_order",
                "tr_decision_context",
                "tr_record_decision",
                "tr_market_snapshot",
                "tr_wait_for_trigger",
            }
        )
        for name in live_tools:
            assert live_tools[name].inputSchema == simulated_tools[name].inputSchema
            assert live_tools[name].inputSchema == blind_tools[name].inputSchema
        assert blind_tools["tr_request_order"].description == live_tools["tr_request_order"].description
        assert blind_tools["tr_request_order"].annotations.destructiveHint is True
        assert blind_tools["tr_request_order"].annotations.openWorldHint is True
        assert "simulation" not in blind_tools["tr_request_order"].description.lower()
        assert "allow_live_auto" in live_tools["tr_request_order"].description
        assert "local in-memory account" in simulated_tools["tr_request_order"].description
        assert simulated_tools["tr_request_order"].annotations.destructiveHint is False
        assert "simulation" in simulated_tools["tr_request_order"].description.lower()
        assert simulated_tools["tr_request_order"].annotations.openWorldHint is False

        calls = [
            ("tr_account_snapshot", {}),
            ("tr_watchlists", {}),
            ("tr_search", {"query": "demo", "asset_type": "stock", "page": 1, "page_size": 20}),
            ("tr_instrument", {"isin": _ISIN, "exchange_id": "LSX"}),
            ("tr_quote", {"isin": _ISIN, "exchange_id": "LSX"}),
            ("tr_candles", {"isin": _ISIN, "range_": "1y", "exchange_id": "LSX"}),
            (
                "tr_analyze",
                {
                    "isin": _ISIN,
                    "indicators": ["close_10_ema"],
                    "range_": "1y",
                    "exchange_id": "LSX",
                },
            ),
            (
                "tr_research_news",
                {"query": "demo", "start_date": "2026-01-01", "end_date": "2026-01-09"},
            ),
            ("tr_company_context", {"isin": _ISIN, "exchange_id": "LSX"}),
            (
                "tr_research_bundle",
                {
                    "isin": _ISIN,
                    "exchange_id": "LSX",
                    "range_": "1y",
                    "indicators": ["close_10_ema"],
                    "news_query": "demo",
                    "news_start_date": "2026-01-01",
                    "news_end_date": "2026-01-09",
                },
            ),
            ("tr_orders", {"include_terminated": False}),
            ("tr_market_snapshot", {"listings": [{"isin": _ISIN, "exchange_id": "LSX"}]}),
            ("tr_wait_for_trigger", {
                "conditions": [{
                    "kind": "price_above", "isin": _ISIN,
                    "exchange_id": "LSX", "price": 1,
                }],
                "timeout_seconds": 1,
            }),
            ("tr_decision_context", {"candidate_isins": [_ISIN]}),
            (
                "tr_record_decision",
                {
                    "record": {
                        "decision_id": "decision-test",
                        "instruments": [{"isin": _ISIN, "exchange_id": "LSX"}],
                        "action": "hold",
                        "thesis_summary": "Hold until the cited evidence or invalidation changes.",
                        "invalidation_conditions": [],
                        "evidence_refs": [],
                    }
                },
            ),
            (
                "tr_preview_order",
                {
                    "isin": _ISIN,
                    "side": "buy",
                    "quantity": 2,
                    "order_type": "limit",
                    "limit_price": 13.2,
                    "exchange_id": "LSX",
                },
            ),
        ]
        results = {}
        for name, arguments in calls:
            results[name] = await call(name, arguments)
        assert "simulation" in str(results["tr_quote"])
        assert results["tr_account_snapshot"]["source"] == "simulation"
        assert results["tr_watchlists"]["result"][0]["source"] == "simulation"
        assert results["tr_watchlists"]["result"][0]["items"][0]["source"] == "simulation"
        assert results["tr_search"]["result"][0]["source"] == "simulation"
        assert results["tr_instrument"]["source"] == "simulation"
        assert results["tr_candles"]["source"] == "simulation"
        assert results["tr_analyze"]["source"] == "simulation"
        assert results["tr_research_news"]["provider"] == "scenario_fixtures"
        assert results["tr_company_context"]["profile"]["status"] == "withheld_current_only"
        assert results["tr_research_bundle"]["candidate"]["instrument"]["isin"] == _ISIN
        assert results["tr_market_snapshot"]["quotes"][0]["isin"] == _ISIN
        assert results["tr_wait_for_trigger"]["status"] == "triggered"
        assert len(results["tr_research_bundle"]["fingerprint"]) == 64
        assert "account_key" not in results["tr_research_bundle"]["account_context"]
        assert results["tr_preview_order"]["simulated"] is True

        order = await call(
            "tr_request_order",
            {
                "isin": _ISIN,
                "exchange_id": "LSX",
                "side": "buy",
                "quantity": 2,
                "order_type": "market",
            },
        )
        assert "filled" in str(order)
        order_id = (await call("tr_orders", {"include_terminated": True}))["result"][0]["order_id"]
        cancellation = await call("tr_request_cancel_order", {"order_id": order_id})
        assert cancellation["state"] == "rejected"
        assert {name for name, _arguments in calls} | {
            "tr_request_order", "tr_request_cancel_order"
        } == set(simulated_tools)
        results["tr_request_order"] = order
        results["tr_request_cancel_order"] = cancellation
        results["post_order_snapshot"] = await call("tr_account_snapshot", {})
        results["post_order_list"] = await call("tr_orders", {"include_terminated": True})
        assert results["post_order_list"]["result"][0]["source"] == "simulation"
        return results

    results = asyncio.run(inspect_servers())
    assert "simulation" in str(results["post_order_snapshot"])
    assert "filled" in str(results["post_order_list"])


def test_simulation_server_does_not_instantiate_the_live_service(tmp_path, monkeypatch):
    from tradingagents.execution.broker.traderepublic.service import TradeRepublicService

    def forbidden(*_args, **_kwargs):
        raise AssertionError("live TradeRepublicService must not be constructed")

    monkeypatch.setattr(TradeRepublicService, "__init__", forbidden)
    for blind in (False, True):
        server = create_simulation_server(_scenario(tmp_path), blind=blind)

        async def listed_tool_names(current_server):
            return {tool.name for tool in await current_server.list_tools()}

        assert "tr_request_order" in asyncio.run(listed_tool_names(server))
        assert "tr_request_cancel_order" in asyncio.run(listed_tool_names(server))


def test_scenario_rejects_partial_or_duplicate_tr_identity_metadata(tmp_path):
    scenario = _scenario(tmp_path)
    config = json.loads(scenario.read_text(encoding="utf-8"))
    config["instruments"]["DEMO"].pop("exchange_id")
    scenario.write_text(json.dumps(config), encoding="utf-8")

    with pytest.raises(ValueError, match="metadata|exchange_id"):
        SimulatedTradeRepublicService(scenario)

    scenario = _scenario(tmp_path)
    config = json.loads(scenario.read_text(encoding="utf-8"))
    config["instruments"]["OTHER"] = dict(config["instruments"]["DEMO"])
    config["instruments"]["OTHER"]["candles"] = "candles.csv"
    scenario.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(ValueError, match="identity more than once"):
        SimulatedTradeRepublicService(scenario)


def test_simulated_server_requires_an_injected_local_service():
    with pytest.raises(RuntimeError, match="local simulated service"):
        create_server(simulated=True)
    with pytest.raises(RuntimeError, match="local simulated service"):
        create_server(StubService(), simulated=True)
    with pytest.raises(RuntimeError, match="isolated local service"):
        create_server(blind=True)


def test_blind_agent_sees_normal_trade_republic_contract_and_data(tmp_path):
    scenario = _scenario(tmp_path)
    server = create_simulation_server(scenario, blind=True)
    live = create_server(StubService())

    async def inspect():
        live_tools = {item.name: item for item in await live.list_tools()}
        blind_tools = {item.name: item for item in await server.list_tools()}
        assert set(blind_tools) == set(live_tools)
        for name in live_tools:
            assert live_tools[name].inputSchema == blind_tools[name].inputSchema
            assert live_tools[name].description == blind_tools[name].description
            assert live_tools[name].annotations == blind_tools[name].annotations
        assert "simulation" not in blind_tools["tr_request_order"].description.lower()
        assert "simulation" not in blind_tools["tr_request_cancel_order"].description.lower()
        assert blind_tools["tr_request_order"].annotations.openWorldHint is True

        async def call(name, arguments):
            _content, structured = await server.call_tool(name, arguments)
            assert structured is not None
            return structured

        account = await call("tr_account_snapshot", {})
        watchlists = await call("tr_watchlists", {})
        search = await call("tr_search", {"query": "demo"})
        quote = await call("tr_quote", {"isin": _ISIN, "exchange_id": "LSX"})
        identity = await call("tr_instrument", {"isin": _ISIN, "exchange_id": "LSX"})
        candles = await call(
            "tr_candles", {"isin": _ISIN, "range_": "1y", "exchange_id": "LSX"}
        )
        analysis = await call(
            "tr_analyze",
            {
                "isin": _ISIN,
                "indicators": ["close_10_ema"],
                "range_": "1y",
                "exchange_id": "LSX",
            },
        )
        open_orders = await call("tr_orders", {"include_terminated": False})
        preview = await call(
            "tr_preview_order",
            {
                "isin": _ISIN,
                "exchange_id": "LSX",
                "side": "buy",
                "quantity": 1,
                "order_type": "market",
            },
        )
        order = await call(
            "tr_request_order",
            {
                "isin": _ISIN,
                "exchange_id": "LSX",
                "side": "buy",
                "quantity": 1,
                "order_type": "market",
            },
        )
        order_id = (await call("tr_orders", {"include_terminated": True}))["result"][0]["order_id"]
        cancellation = await call("tr_request_cancel_order", {"order_id": order_id})
        orders = await call("tr_orders", {"include_terminated": True})
        return (
            account, watchlists, search, quote, identity, candles, analysis,
            open_orders, preview, order, cancellation, orders,
        )

    (
        account,
        watchlists,
        search,
        quote,
        identity,
        candles,
        analysis,
        open_orders,
        preview,
        order,
        cancellation,
        orders,
    ) = asyncio.run(inspect())
    assert account["source"] == quote["source"] == "trade_republic"
    assert watchlists["result"][0]["source"] == "trade_republic"
    assert search["result"][0]["source"] == "trade_republic"
    assert identity["source"] == "trade_republic"
    assert candles["source"] == analysis["source"] == "trade_republic"
    assert open_orders["result"] == []
    assert "simulation" not in json.dumps(account).lower()
    assert "simulation" not in json.dumps(quote).lower()
    for result in (watchlists, search, candles, analysis, preview, order, cancellation, orders):
        assert "simulation" not in json.dumps(result).lower()
    assert preview["quote"]["source"] == "trade_republic"
    assert preview["intent"]["mode"] == "live"
    assert "simulated" not in preview
    assert order["state"] == "filled"
    assert "simulated" not in order and "approval" not in order
    assert cancellation["state"] == "rejected"
    assert "simulated" not in cancellation
    assert not str(order.get("order_id", "")).startswith("sim-")
    assert orders["result"][0]["source"] == "trade_republic"
    assert "simulation" not in json.dumps(orders).lower()


def test_blind_deferred_order_hides_replay_schedule_and_transparent_mode_keeps_it(tmp_path):
    scenario = _scenario(tmp_path)
    blind_server = create_simulation_server(
        scenario, blind=True, as_of="2026-01-07", defer_fills=True
    )
    transparent_server = create_simulation_server(
        scenario, as_of="2026-01-07", defer_fills=True
    )
    order_request = {
        "isin": _ISIN,
        "exchange_id": "LSX",
        "side": "buy",
        "quantity": 1,
        "order_type": "market",
    }

    async def call(server, name, arguments):
        _content, structured = await server.call_tool(name, arguments)
        assert structured is not None
        return structured

    async def inspect():
        blind_order = await call(blind_server, "tr_request_order", order_request)
        blind_orders = await call(
            blind_server, "tr_orders", {"include_terminated": True}
        )
        transparent_order = await call(
            transparent_server, "tr_request_order", order_request
        )
        return blind_order, blind_orders, transparent_order

    blind_order, blind_orders, transparent_order = asyncio.run(inspect())
    blind_output = json.dumps((blind_order, blind_orders), ensure_ascii=False).casefold()

    assert blind_order["state"] == "open"
    assert blind_order["reason"] == "accepted"
    assert blind_order["filled_quantity"] == 0
    assert blind_orders["result"][0]["status"] == "open"
    assert blind_orders["result"][0]["source"] == "trade_republic"
    for internal_marker in ("simulation", "simulated", "next_candle", "defer", "replay"):
        assert internal_marker not in blind_output
    assert transparent_order["reason"] == "deferred_until_next_candle"
    assert transparent_order["simulated"] is True


def test_blind_research_results_hide_internal_fixture_provenance(tmp_path):
    scenario = _scenario(tmp_path)
    server = create_simulation_server(
        scenario, blind=True, as_of="2026-01-09T00:00:00Z"
    )

    async def inspect():
        async def call(name, arguments):
            _content, structured = await server.call_tool(name, arguments)
            assert structured is not None
            return structured

        return {
            "news": await call("tr_research_news", {
                "query": "demo", "start_date": "2026-01-01",
                "end_date": "2026-01-09", "isin": _ISIN, "exchange_id": "LSX",
            }),
            "company": await call("tr_company_context", {
                "isin": _ISIN, "exchange_id": "LSX", "as_of": "2026-01-09T00:00:00Z",
            }),
            "bundle": await call("tr_research_bundle", {
                "isin": _ISIN, "exchange_id": "LSX", "news_query": "demo",
                "news_start_date": "2026-01-01", "news_end_date": "2026-01-09",
            }),
        }

    results = asyncio.run(inspect())
    serialized = json.dumps(results, ensure_ascii=False).casefold()

    assert "scenario_fixtures" not in serialized
    assert "local dated fixture" not in serialized
    assert "local point-in-time fixture" not in serialized
    assert results["news"]["status"] == "coverage_unknown"
    assert results["company"]["profile"]["status"] == "withheld_current_only"
    assert {gap["reason"] for gap in results["bundle"]["coverage_gaps"]} == {
        "current_only", "news_coverage_unknown",
    }


def test_blind_research_results_keep_real_source_attribution(tmp_path):
    scenario = _scenario(tmp_path)
    config = json.loads(scenario.read_text(encoding="utf-8"))
    config["research"] = {"items": [
        {
            "kind": "news", "provider": "Reuters", "instrument_isin": _ISIN,
            "exchange_id": "LSX", "query": "demo",
            "published_at": "2026-01-08T12:00:00Z",
            "retrieved_at": "2026-01-08T13:00:00Z",
            "title": "Demo reports quarterly results", "summary": "Revenue increased.",
            "url": "https://news.example/demo-results", "vintage": "point_in_time",
        },
        {
            "kind": "fundamental", "provider": "SEC EDGAR", "instrument_isin": _ISIN,
            "exchange_id": "LSX", "observed_at": "2026-01-08T12:00:00Z",
            "retrieved_at": "2026-01-08T13:00:00Z", "title": "Quarterly filing",
            "payload": {"revenue": 125}, "vintage": "point_in_time",
        },
    ]}
    scenario.write_text(json.dumps(config), encoding="utf-8")
    server = create_simulation_server(
        scenario, blind=True, as_of="2026-01-09T00:00:00Z"
    )

    async def inspect():
        async def call(name, arguments):
            _content, structured = await server.call_tool(name, arguments)
            assert structured is not None
            return structured

        news = await call("tr_research_news", {
            "query": "demo", "start_date": "2026-01-01",
            "end_date": "2026-01-09", "isin": _ISIN, "exchange_id": "LSX",
        })
        company = await call("tr_company_context", {
            "isin": _ISIN, "exchange_id": "LSX", "as_of": "2026-01-09T00:00:00Z",
        })
        bundle = await call("tr_research_bundle", {
            "isin": _ISIN, "exchange_id": "LSX", "news_query": "demo",
            "news_start_date": "2026-01-01", "news_end_date": "2026-01-09",
        })
        return news, company, bundle

    news, company, bundle = asyncio.run(inspect())
    serialized = json.dumps((news, company, bundle), ensure_ascii=False).casefold()

    assert "scenario_fixtures" not in serialized
    assert "local dated fixture" not in serialized
    assert "local point-in-time fixture" not in serialized
    assert news["items"][0]["provider"] == "Reuters"
    assert news["items"][0]["published_at"] == "2026-01-08T12:00:00+00:00"
    assert json.loads(company["profile"]["content"])[0]["provider"] == "SEC EDGAR"
    assert bundle["candidate"]["news"][0]["provider"] == "Reuters"
    assert bundle["candidate"]["news"][0]["source_name"] == "Reuters"


def test_simulation_scenario_rejects_currency_mismatch(tmp_path):
    scenario = _scenario(tmp_path)
    config = json.loads(scenario.read_text(encoding="utf-8"))
    config["instruments"]["DEMO"]["currency"] = "USD"
    scenario.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(ValueError, match="currency conversion is not supported"):
        SimulatedTradeRepublicService(scenario)


def test_simulation_scenario_rejects_sell_slippage_that_would_make_price_nonpositive(tmp_path):
    scenario = _scenario(tmp_path)
    config = json.loads(scenario.read_text(encoding="utf-8"))
    config["fill_model"]["slippage_bps"] = 10000
    scenario.write_text(json.dumps(config), encoding="utf-8")
    with pytest.raises(ValueError, match="slippage_bps must be below 10000"):
        SimulatedTradeRepublicService(scenario)
