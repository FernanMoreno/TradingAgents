"""Telegram approval: message shape, allow-lists, nonce, token never leaked."""

import pytest

from tradingagents.execution.approval import ApprovalPolicy, TelegramAccess
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.models import IntentState, OrderIntent, OrderSide
from tradingagents.execution.store import ExecutionStore
from tradingagents.execution.telegram import (
    TelegramClient,
    TelegramError,
    handle_callback,
    pending_message,
    poll_once,
)

TOKEN = "123456:SECRET-TOKEN-VALUE"
POLICY = ApprovalPolicy(telegram=TelegramAccess(allowed_chat_ids=[42], allowed_user_ids=[7]))


def _pending_intent(store):
    intent = OrderIntent(intent_id="abc123", client_order_id="ta-abc123", run_id="r", ticker="AAPL",
                         trade_date="2026-09-28", side=OrderSide.BUY, qty=5, limit_price=101.0,
                         reference_price=100.0, rating="Buy", sizing_source="table", mode="paper",
                         state=IntentState.PENDING_APPROVAL, nonce="n0nce", expires_at=2e9,
                         evidence_strength="weak")
    store.insert_intent(intent)
    return intent


def _callback(data, chat=42, user=7):
    return {"id": "cb1", "data": data, "from": {"id": user}, "message": {"chat": {"id": chat}}}


@pytest.fixture()
def store(tmp_path):
    return ExecutionStore(tmp_path / "s.db")


@pytest.mark.unit
def test_pending_message_has_details_and_two_buttons(store):
    intent = _pending_intent(store)
    text, markup = pending_message(intent, "manual_mode")
    assert "AAPL" in text and "BUY 5" in text and "weak" in text
    buttons = markup["inline_keyboard"][0]
    assert [b["callback_data"] for b in buttons] == ["a:abc123:n0nce", "r:abc123:n0nce"]
    assert all(len(b["callback_data"]) <= 64 for b in buttons)


@pytest.mark.unit
def test_pending_message_displays_exact_mandate_provenance_and_currency(store):
    intent = _pending_intent(store).model_copy(update={
        "instrument_currency": "EUR", "mandate_id": "mandate-1", "mandate_revision": 3,
        "operator_client": "codex", "client_request_id": "request-1", "decision_id": "decision-1",
    })
    text, _ = pending_message(intent, "manual_mode")
    assert "EUR" in text and "USD" not in text
    assert "Mandate: mandate-1 rev 3" in text
    assert "codex / request-1 / decision-1" in text


@pytest.mark.unit
def test_authorized_approval_decides_the_intent(store):
    _pending_intent(store)
    answer = handle_callback(_callback("a:abc123:n0nce"), store, POLICY, AuditLog(store))
    assert "approved" in answer.lower()
    assert store.get_intent("abc123").state == IntentState.APPROVED


@pytest.mark.unit
@pytest.mark.parametrize("chat,user", [(99, 7), (42, 99)])
def test_unauthorized_chat_or_user_is_ignored_and_audited(store, chat, user):
    _pending_intent(store)
    audit = AuditLog(store)
    answer = handle_callback(_callback("a:abc123:n0nce", chat, user), store, POLICY, audit)
    assert "not authorized" in answer.lower()
    assert store.get_intent("abc123").state == IntentState.PENDING_APPROVAL
    assert any(e["type"] == "unauthorized_approval" for e in audit.events())


@pytest.mark.unit
def test_empty_allow_lists_authorize_nobody(store):
    _pending_intent(store)
    handle_callback(_callback("a:abc123:n0nce"), store, ApprovalPolicy(), AuditLog(store))
    assert store.get_intent("abc123").state == IntentState.PENDING_APPROVAL


@pytest.mark.unit
def test_forged_nonce_and_garbage_data_do_nothing(store):
    _pending_intent(store)
    handle_callback(_callback("a:abc123:forged"), store, POLICY, AuditLog(store))
    handle_callback(_callback("drop table"), store, POLICY, AuditLog(store))
    assert store.get_intent("abc123").state == IntentState.PENDING_APPROVAL


@pytest.mark.unit
def test_reject_button(store):
    _pending_intent(store)
    handle_callback(_callback("r:abc123:n0nce"), store, POLICY, AuditLog(store))
    assert store.get_intent("abc123").state == IntentState.REJECTED


class _Transport:
    """Records calls to the Bot API; can fail."""

    def __init__(self, updates=None, fail=False):
        self.calls, self.updates, self.fail = [], updates or [], fail

    def post(self, url, json=None, timeout=None):
        self.calls.append((url, json))
        if self.fail:
            raise ConnectionError(f"cannot reach {url}")
        method = url.rsplit("/", 1)[-1]
        result = self.updates if method == "getUpdates" else {"message_id": 1}
        return type("R", (), {"json": lambda self: {"ok": True, "result": result},
                              "raise_for_status": lambda self: None})()


@pytest.mark.unit
def test_client_errors_never_contain_the_token():
    client = TelegramClient(TOKEN, transport=_Transport(fail=True))
    with pytest.raises(TelegramError) as exc:
        client.send_message(42, "hi")
    assert "SECRET-TOKEN-VALUE" not in str(exc.value)


@pytest.mark.unit
def test_poll_once_handles_callbacks_and_advances_offset(store):
    _pending_intent(store)
    updates = [{"update_id": 10, "callback_query": _callback("a:abc123:n0nce")}]
    transport = _Transport(updates=updates)
    offset = poll_once(TelegramClient(TOKEN, transport=transport), store, POLICY, AuditLog(store), 0)
    assert offset == 11
    assert store.get_intent("abc123").state == IntentState.APPROVED
    assert any(url.endswith("answerCallbackQuery") for url, _ in transport.calls)
