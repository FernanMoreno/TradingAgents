"""SQLite state for execution: intents, kill switch, run lease, failure counter.

WAL mode plus compare-and-set updates (``UPDATE ... WHERE state = ?``) make
every state change single-shot across processes.
"""

from __future__ import annotations

import sqlite3
import time
from contextlib import contextmanager
from pathlib import Path

from pydantic import BaseModel

from tradingagents.execution.models import IntentState, OrderIntent

_SCHEMA = """
CREATE TABLE IF NOT EXISTS intents (
    intent_id TEXT PRIMARY KEY,
    client_order_id TEXT NOT NULL UNIQUE,
    trade_date TEXT NOT NULL,
    state TEXT NOT NULL,
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS kill_switch (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    active INTEGER NOT NULL,
    reason TEXT,
    activated_by TEXT,
    at REAL
);
CREATE TABLE IF NOT EXISTS lease (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    holder TEXT NOT NULL,
    expires_at REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS failures (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    consecutive INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS approvals (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    intent_id TEXT NOT NULL,
    nonce TEXT NOT NULL,
    decision TEXT NOT NULL,
    channel TEXT NOT NULL,
    actor TEXT NOT NULL,
    at REAL NOT NULL,
    -- One decision per queuing: re-queuing issues a new nonce.
    UNIQUE (intent_id, nonce)
);
CREATE TABLE IF NOT EXISTS audit (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    at REAL NOT NULL,
    type TEXT NOT NULL,
    intent_id TEXT,
    payload_json TEXT NOT NULL,
    prev_hash TEXT NOT NULL,
    hash TEXT NOT NULL
);
"""

_SENT_STATES = (IntentState.SUBMITTING.value, IntentState.SUBMITTED.value, IntentState.UNKNOWN.value)


class KillSwitchStatus(BaseModel):
    active: bool
    reason: str | None = None
    activated_by: str | None = None


class ExecutionStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # executescript commits on its own, so the schema is created outside the
        # transactional connect() block.
        conn = sqlite3.connect(self.path, timeout=30)
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.executescript(_SCHEMA)
        finally:
            conn.close()

    @contextmanager
    def connect(self):
        conn = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("BEGIN IMMEDIATE")
            yield conn
            conn.execute("COMMIT")
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        finally:
            conn.close()

    # --- intents -----------------------------------------------------------

    def insert_intent(self, intent: OrderIntent) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO intents (intent_id, client_order_id, trade_date, state, body) "
                "VALUES (?, ?, ?, ?, ?)",
                (intent.intent_id, intent.client_order_id, intent.trade_date,
                 intent.state.value, intent.model_dump_json()),
            )

    def get_intent(self, intent_id: str) -> OrderIntent | None:
        with self.connect() as conn:
            row = conn.execute("SELECT state, body FROM intents WHERE intent_id = ?",
                               (intent_id,)).fetchone()
        return self._row_to_intent(row)

    def find_by_client_order_id(self, client_order_id: str) -> OrderIntent | None:
        with self.connect() as conn:
            row = conn.execute("SELECT state, body FROM intents WHERE client_order_id = ?",
                               (client_order_id,)).fetchone()
        return self._row_to_intent(row)

    @staticmethod
    def _row_to_intent(row) -> OrderIntent | None:
        if row is None:
            return None
        intent = OrderIntent.model_validate_json(row["body"])
        return intent.model_copy(update={"state": IntentState(row["state"])})

    def transition(self, intent_id: str, expected: IntentState, new: IntentState,
                   reason: str | None = None) -> bool:
        """Move ``intent_id`` from ``expected`` to ``new``; False if another actor won."""
        with self.connect() as conn:
            row = conn.execute("SELECT body FROM intents WHERE intent_id = ? AND state = ?",
                               (intent_id, expected.value)).fetchone()
            if row is None:
                return False
            body = OrderIntent.model_validate_json(row["body"]).model_copy(
                update={"state": new, "reason": reason})
            cur = conn.execute(
                "UPDATE intents SET state = ?, body = ? WHERE intent_id = ? AND state = ?",
                (new.value, body.model_dump_json(), intent_id, expected.value),
            )
            return cur.rowcount == 1

    def list_by_state(self, state: IntentState) -> list[OrderIntent]:
        with self.connect() as conn:
            rows = conn.execute("SELECT state, body FROM intents WHERE state = ? ORDER BY rowid",
                                (state.value,)).fetchall()
        return [self._row_to_intent(r) for r in rows]

    def replace_body(self, intent: OrderIntent) -> None:
        """Rewrite an intent's stored fields, keeping its current state."""
        with self.connect() as conn:
            row = conn.execute("SELECT state FROM intents WHERE intent_id = ?", (intent.intent_id,)).fetchone()
            body = intent.model_copy(update={"state": IntentState(row["state"])})
            conn.execute("UPDATE intents SET body = ? WHERE intent_id = ?",
                         (body.model_dump_json(), intent.intent_id))

    def decide(self, intent_id: str, decision: str, channel: str, actor: str,
               nonce: str | None = None) -> tuple[bool, str]:
        """Approve or reject a pending intent exactly once; returns (done, reason).

        ``nonce`` is checked when given (Telegram buttons carry it). The first
        decision wins across channels and processes.
        """
        if decision not in ("approve", "reject"):
            return False, "bad_decision"
        new = IntentState.APPROVED if decision == "approve" else IntentState.REJECTED
        with self.connect() as conn:
            row = conn.execute("SELECT state, body FROM intents WHERE intent_id = ?", (intent_id,)).fetchone()
            if row is None:
                return False, "unknown_intent"
            if row["state"] != IntentState.PENDING_APPROVAL.value:
                return False, "not_pending"
            intent = OrderIntent.model_validate_json(row["body"])
            if nonce is not None and nonce != intent.nonce:
                return False, "bad_nonce"
            try:
                conn.execute("INSERT INTO approvals (intent_id, nonce, decision, channel, actor, at) "
                             "VALUES (?, ?, ?, ?, ?, ?)",
                             (intent_id, intent.nonce or "", decision, channel, actor, time.time()))
            except sqlite3.IntegrityError:
                return False, "already_decided"
            body = intent.model_copy(update={"state": new})
            cur = conn.execute("UPDATE intents SET state = ?, body = ? WHERE intent_id = ? AND state = ?",
                               (new.value, body.model_dump_json(), intent_id,
                                IntentState.PENDING_APPROVAL.value))
            if cur.rowcount != 1:
                raise sqlite3.IntegrityError("pending intent changed during decision")
        return True, decision + "d" if decision == "approve" else "rejected"

    def reopen(self, intent: OrderIntent, expected: IntentState) -> bool:
        """Put a rejected or failed intent back to PROPOSED with its re-gated body."""
        if expected not in (IntentState.REJECTED_BY_GATE, IntentState.FAILED, IntentState.APPROVED):
            return False
        body = intent.model_copy(update={"state": IntentState.PROPOSED, "reason": None})
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE intents SET state = ?, body = ? WHERE intent_id = ? AND state = ?",
                (IntentState.PROPOSED.value, body.model_dump_json(), intent.intent_id, expected.value),
            )
            return cur.rowcount == 1

    def all_intents(self) -> list[OrderIntent]:
        with self.connect() as conn:
            rows = conn.execute("SELECT body, state FROM intents ORDER BY rowid").fetchall()
        return [i for i in (self._row_to_intent(r) for r in rows) if i is not None]

    def orders_sent_on(self, trade_date: str) -> int:
        placeholders = ",".join("?" * len(_SENT_STATES))
        with self.connect() as conn:
            row = conn.execute(
                f"SELECT COUNT(*) FROM intents WHERE trade_date = ? AND state IN ({placeholders})",
                (trade_date, *_SENT_STATES),
            ).fetchone()
        return int(row[0])

    # --- kill switch -------------------------------------------------------

    def kill_switch(self) -> KillSwitchStatus:
        with self.connect() as conn:
            row = conn.execute("SELECT active, reason, activated_by FROM kill_switch WHERE id = 1").fetchone()
        if row is None or not row["active"]:
            return KillSwitchStatus(active=False)
        return KillSwitchStatus(active=True, reason=row["reason"], activated_by=row["activated_by"])

    def activate_kill_switch(self, reason: str, activated_by: str) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO kill_switch (id, active, reason, activated_by, at) VALUES (1, 1, ?, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET active = 1, reason = excluded.reason, "
                "activated_by = excluded.activated_by, at = excluded.at",
                (reason, activated_by, time.time()),
            )

    def deactivate_kill_switch(self) -> None:
        with self.connect() as conn:
            conn.execute("UPDATE kill_switch SET active = 0 WHERE id = 1")

    # --- lease -------------------------------------------------------------

    def acquire_lease(self, holder: str, ttl_seconds: float) -> bool:
        now = time.time()
        with self.connect() as conn:
            row = conn.execute("SELECT holder, expires_at FROM lease WHERE id = 1").fetchone()
            if row is not None and row["expires_at"] > now and row["holder"] != holder:
                return False
            conn.execute(
                "INSERT INTO lease (id, holder, expires_at) VALUES (1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET holder = excluded.holder, expires_at = excluded.expires_at",
                (holder, now + ttl_seconds),
            )
            return True

    def release_lease(self, holder: str) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM lease WHERE id = 1 AND holder = ?", (holder,))

    # --- failures ----------------------------------------------------------

    def consecutive_failures(self) -> int:
        with self.connect() as conn:
            row = conn.execute("SELECT consecutive FROM failures WHERE id = 1").fetchone()
        return int(row["consecutive"]) if row else 0

    def record_failure(self) -> None:
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO failures (id, consecutive) VALUES (1, 1) "
                "ON CONFLICT(id) DO UPDATE SET consecutive = consecutive + 1"
            )

    def reset_failures(self) -> None:
        with self.connect() as conn:
            conn.execute("DELETE FROM failures WHERE id = 1")
