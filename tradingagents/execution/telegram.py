"""Telegram approvals over the Bot API, with plain HTTP (httpx, no bot framework).

The token comes only from ``TELEGRAM_BOT_TOKEN`` and never appears in errors,
logs or audit entries. A button press counts only from an allowed chat AND an
allowed user, and only with the nonce issued when the order was queued.
"""

from __future__ import annotations

import logging

from tradingagents.execution.approval import ApprovalPolicy
from tradingagents.execution.audit import AuditLog
from tradingagents.execution.models import OrderIntent
from tradingagents.execution.store import ExecutionStore

logger = logging.getLogger(__name__)

_API = "https://api.telegram.org/bot{token}/{method}"


class TelegramError(RuntimeError):
    """A Bot API call failed. The message never includes the token."""


class TelegramClient:
    def __init__(self, token: str, transport=None, timeout: float = 35.0):
        if not token:
            raise TelegramError("TELEGRAM_BOT_TOKEN is not set")
        self._token = token
        self._timeout = timeout
        if transport is None:
            import httpx

            transport = httpx.Client()
        self._http = transport

    def _call(self, method: str, payload: dict) -> object:
        url = _API.format(token=self._token, method=method)
        try:
            response = self._http.post(url, json=payload, timeout=self._timeout)
            response.raise_for_status()
            body = response.json()
        except Exception as exc:
            raise TelegramError(f"Telegram {method} failed: "
                                f"{str(exc).replace(self._token, '<token>')}") from None
        if not body.get("ok"):
            raise TelegramError(f"Telegram {method} refused: {body.get('description', 'unknown error')}")
        return body.get("result")

    def send_message(self, chat_id: int, text: str, reply_markup: dict | None = None) -> None:
        payload = {"chat_id": chat_id, "text": text}
        if reply_markup:
            payload["reply_markup"] = reply_markup
        self._call("sendMessage", payload)

    def get_updates(self, offset: int, timeout: int = 25) -> list[dict]:
        return self._call("getUpdates", {"offset": offset, "timeout": timeout,
                                         "allowed_updates": ["callback_query"]}) or []

    def answer_callback(self, callback_id: str, text: str) -> None:
        self._call("answerCallbackQuery", {"callback_query_id": callback_id, "text": text[:190]})


def pending_message(intent: OrderIntent, reason: str) -> tuple[str, dict]:
    """Human-readable order summary plus approve/reject buttons."""
    notional = intent.qty * intent.limit_price
    currency = intent.instrument_currency or "currency unknown"
    text = (
        f"Order waiting for approval ({intent.mode.upper()})\n"
        f"{intent.ticker}: {intent.side.value.upper()} {intent.qty} @ limit {intent.limit_price:.2f}"
        f" (~{notional:,.2f} {currency})\n"
        f"Rating: {intent.rating} · evidence: {intent.evidence_strength or 'not assessed'}\n"
        + (f"Vote: {intent.vote_summary}\n" if intent.vote_summary else "")
        + (f"Mandate: {intent.mandate_id} rev {intent.mandate_revision}\n"
           if intent.mandate_id else "")
        + (f"Client/request/decision: {intent.operator_client or '-'} / "
           f"{intent.client_request_id or '-'} / {intent.decision_id or '-'}\n"
           if intent.mandate_id or intent.client_request_id or intent.decision_id else "")
        + f"Why approval: {reason}\n"
        f"Intent: {intent.intent_id}"
    )
    markup = {"inline_keyboard": [[
        {"text": "Approve", "callback_data": f"a:{intent.intent_id}:{intent.nonce}"},
        {"text": "Reject", "callback_data": f"r:{intent.intent_id}:{intent.nonce}"},
    ]]}
    return text, markup


def handle_callback(callback: dict, store: ExecutionStore, policy: ApprovalPolicy,
                    audit: AuditLog) -> str:
    """Apply one button press; returns the text to show the presser."""
    chat_id = ((callback.get("message") or {}).get("chat") or {}).get("id")
    user_id = (callback.get("from") or {}).get("id")
    access = policy.telegram
    if chat_id not in access.allowed_chat_ids or user_id not in access.allowed_user_ids:
        audit.append("unauthorized_approval", {"channel": "telegram", "chat_id": chat_id,
                                               "user_id": user_id})
        return "Not authorized."
    parts = str(callback.get("data") or "").split(":")
    if len(parts) != 3 or parts[0] not in ("a", "r"):
        return "Unrecognized action."
    action, intent_id, nonce = parts
    decision = "approve" if action == "a" else "reject"
    ok, reason = store.decide(intent_id, decision, channel="telegram", actor=str(user_id), nonce=nonce)
    if not ok:
        return f"Not applied: {reason}."
    audit.append("approval", {"decision": decision, "channel": "telegram", "actor": str(user_id)},
                 intent_id=intent_id)
    return "Approved. It will be sent after a final risk check." if decision == "approve" else "Rejected."


def poll_once(client: TelegramClient, store: ExecutionStore, policy: ApprovalPolicy,
              audit: AuditLog, offset: int, timeout: int = 25) -> int:
    """Fetch and apply pending button presses; returns the next update offset."""
    for update in client.get_updates(offset, timeout=timeout):
        offset = max(offset, int(update["update_id"]) + 1)
        callback = update.get("callback_query")
        if not callback:
            continue
        answer = handle_callback(callback, store, policy, audit)
        try:
            client.answer_callback(callback["id"], answer)
        except TelegramError as exc:
            logger.warning("could not answer Telegram callback: %s", exc)
    return offset


class TelegramNotifier:
    """Sends each newly queued order to every allowed chat."""

    def __init__(self, client: TelegramClient, policy_source):
        self.client = client
        self._policy = policy_source  # callable returning the current ApprovalPolicy

    def __call__(self, intent: OrderIntent, reason: str) -> None:
        text, markup = pending_message(intent, reason)
        for chat_id in self._policy().telegram.allowed_chat_ids:
            self.client.send_message(chat_id, text, markup)

    def alert(self, text: str) -> None:
        for chat_id in self._policy().telegram.allowed_chat_ids:
            self.client.send_message(chat_id, text)
