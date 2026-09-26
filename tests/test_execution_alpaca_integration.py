"""Optional read-only checks against a real Alpaca PAPER account.

Run with ``pytest -m integration`` after setting paper ALPACA_API_KEY and
ALPACA_SECRET_KEY. Nothing here places an order.
"""

import os

import pytest

pytestmark = [
    pytest.mark.integration,
    pytest.mark.skipif(not (os.getenv("ALPACA_API_KEY") and os.getenv("ALPACA_SECRET_KEY")),
                       reason="paper Alpaca keys not set"),
]


def _broker():
    pytest.importorskip("alpaca")
    from tradingagents.execution.broker.alpaca import AlpacaBroker

    return AlpacaBroker(paper=True, api_key=os.environ["ALPACA_API_KEY"],
                        secret_key=os.environ["ALPACA_SECRET_KEY"])


def test_paper_snapshot_is_paper_and_well_formed():
    snap = _broker().snapshot()
    assert snap.account_mode == "paper"
    assert snap.equity >= 0 and snap.cash is not None


def test_paper_clock_answers():
    assert isinstance(_broker().clock().is_open, bool)


def test_unknown_client_order_id_is_not_found():
    assert _broker().find_order("ta-integration-does-not-exist") is None
