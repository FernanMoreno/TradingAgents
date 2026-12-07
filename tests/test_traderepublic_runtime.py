from cli import exec_commands
from tradingagents.execution.broker.fake import FakeBroker
from tradingagents.execution.broker.traderepublic.broker import TradeRepublicBroker
from tradingagents.execution.models import BrokerSnapshot
from tradingagents.execution.runner import portfolio_from_snapshot


def test_execution_runtime_uses_trade_republic_live_and_local_paper():
    live = exec_commands._broker(live=True)
    paper = exec_commands._broker(live=False)

    assert isinstance(live, TradeRepublicBroker)
    assert isinstance(paper, FakeBroker)
    assert paper.snapshot().account_mode == "paper"


def test_agent_portfolio_uses_the_broker_account_currency():
    portfolio = portfolio_from_snapshot(BrokerSnapshot(
        cash=1200,
        equity=1200,
        positions={},
        position_values={},
        open_orders=[],
        market_open=True,
        account_mode="live",
        currency="EUR",
    ))

    assert portfolio.currency == "EUR"
