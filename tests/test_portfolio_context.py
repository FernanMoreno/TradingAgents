"""Broker-neutral portfolio records and their deterministic snapshot adapter."""

import json

import pytest

from tradingagents.execution.models import BrokerSnapshot
from tradingagents.execution.runner import portfolio_from_snapshot
from tradingagents.portfolio import PortfolioContext, Position, load_portfolio


@pytest.mark.unit
def test_position_in_the_analyzed_instrument_leads_render():
    portfolio = PortfolioContext(
        cash=1200, currency="EUR",
        positions=[Position(ticker="MSFT", quantity=4),
                   Position(ticker="AAPL", quantity=3, average_price=91.5)],
    )
    text = portfolio.render("aapl")
    assert text.index("AAPL") < text.index("MSFT")
    assert "3 units" in text and "average price 91.50" in text
    assert "1,200.00 EUR" in text


@pytest.mark.unit
def test_flat_book_reports_no_position():
    assert "No current position in AAPL" in PortfolioContext().render("AAPL")


@pytest.mark.unit
def test_position_lookup_ignores_ticker_case_and_spacing():
    portfolio = PortfolioContext(positions=[Position(ticker="aapl", quantity=2)])
    assert portfolio.position_in("AAPL").quantity == 2


@pytest.mark.unit
def test_load_portfolio_validates_json(tmp_path):
    path = tmp_path / "portfolio.json"
    path.write_text(json.dumps({"cash": 10, "currency": "USD",
                                "positions": [{"ticker": "AAPL", "quantity": 1}]}))
    assert load_portfolio(path).position_in("AAPL").quantity == 1
    path.write_text("{")
    with pytest.raises(ValueError, match="not usable"):
        load_portfolio(path)


@pytest.mark.unit
def test_fingerprint_changes_with_the_book():
    original = PortfolioContext(cash=10, positions=[Position(ticker="AAPL", quantity=1)])
    changed = original.model_copy(update={"cash": 11})
    assert original.fingerprint() != changed.fingerprint()


@pytest.mark.unit
def test_portfolio_adapter_uses_current_broker_snapshot():
    snapshot = BrokerSnapshot(cash=1000, equity=1100, currency="EUR",
                              positions={"AAPL": 2}, position_values={"AAPL": 100},
                              market_open=True, account_mode="paper")
    portfolio = portfolio_from_snapshot(snapshot)
    assert portfolio.cash == 1000 and portfolio.currency == "EUR"
    assert portfolio.position_in("AAPL").quantity == 2
