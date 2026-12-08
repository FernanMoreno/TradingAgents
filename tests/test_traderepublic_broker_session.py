import pytest

import tradingagents.execution.broker.traderepublic.broker as broker_module
from tradingagents.execution.broker.port import BrokerError
from tradingagents.execution.broker.traderepublic.broker import TradeRepublicBroker
from tradingagents.execution.broker.traderepublic.client import FileSessionStore, MemorySessionStore


def _session_data():
    return {
        "device_id": "test-device-id",
        "cookies": [{
            "name": "tr_session",
            "value": "session-secret",
            "domain": ".traderepublic.com",
            "path": "/",
            "expires": None,
            "secure": True,
        }],
    }


def _configure_file_store(monkeypatch, path):
    monkeypatch.setenv("TRADINGAGENTS_TR_SESSION_STORE", "file")
    monkeypatch.setenv("TRADINGAGENTS_TR_SESSION_FILE", str(path))
    monkeypatch.delenv("TRADINGAGENTS_TR_PHONE", raising=False)


def test_default_broker_loads_file_session_without_phone(monkeypatch, tmp_path):
    session_path = tmp_path / "private-session"
    FileSessionStore(session_path).save("login-account", _session_data())
    _configure_file_store(monkeypatch, session_path)

    client = TradeRepublicBroker._default_client()

    assert client.session.phone is None
    assert client.session.has_session


def test_default_broker_rejects_missing_file_session_without_phone(monkeypatch, tmp_path):
    _configure_file_store(monkeypatch, tmp_path / "missing-session")

    with pytest.raises(BrokerError, match="session is missing"):
        TradeRepublicBroker._default_client()


def test_default_broker_still_requires_phone_for_account_keyed_store(monkeypatch):
    monkeypatch.setenv("TRADINGAGENTS_TR_SESSION_STORE", "keyring")
    monkeypatch.delenv("TRADINGAGENTS_TR_PHONE", raising=False)
    monkeypatch.setattr(broker_module, "default_session_store", MemorySessionStore)

    with pytest.raises(BrokerError, match="TRADINGAGENTS_TR_PHONE"):
        TradeRepublicBroker._default_client()
