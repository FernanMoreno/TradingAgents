"""SQLite state for execution: intents, kill switch, run lease, failure counter.

WAL mode plus compare-and-set updates (``UPDATE ... WHERE state = ?``) make
every state change single-shot across processes.
"""

from __future__ import annotations

import hashlib
import json
import math
import os
import sqlite3
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import date, datetime, timezone
from pathlib import Path

from pydantic import BaseModel

from tradingagents.execution.audit_integrity import _GENESIS, _digest, verify_chain
from tradingagents.execution.models import (
    TERMINAL_ORDER_STATUSES,
    BrokerOrder,
    CancellationRequest,
    IntentState,
    OrderIntent,
)

_SCHEMA_INIT_LOCK = threading.Lock()

_SCHEMA = """
CREATE TABLE IF NOT EXISTS post_fill_exits (
    exit_id TEXT PRIMARY KEY, account_key TEXT NOT NULL, mode TEXT NOT NULL,
    client_order_id TEXT NOT NULL, state TEXT NOT NULL, body TEXT NOT NULL,
    freeze_hash TEXT NOT NULL, revision INTEGER NOT NULL,
    UNIQUE(account_key, mode, client_order_id)
);
CREATE TABLE IF NOT EXISTS post_fill_entries (
    post_fill_id TEXT PRIMARY KEY, account_key TEXT NOT NULL, mode TEXT NOT NULL,
    client_order_id TEXT NOT NULL, state TEXT NOT NULL, body TEXT NOT NULL,
    freeze_hash TEXT NOT NULL, revision INTEGER NOT NULL,
    UNIQUE(account_key, mode, client_order_id)
);
CREATE TABLE IF NOT EXISTS entry_lifecycles (
    lifecycle_id TEXT PRIMARY KEY,
    account_key TEXT NOT NULL,
    mode TEXT NOT NULL,
    client_order_id TEXT NOT NULL,
    state TEXT NOT NULL,
    body TEXT NOT NULL,
    freeze_hash TEXT NOT NULL,
    revision INTEGER NOT NULL,
    UNIQUE (account_key, mode, client_order_id)
);

CREATE TABLE IF NOT EXISTS protections (
    protection_id TEXT PRIMARY KEY,
    account_key TEXT NOT NULL,
    mode TEXT NOT NULL,
    ticker TEXT NOT NULL,
    position_epoch TEXT NOT NULL,
    generation INTEGER NOT NULL,
    state TEXT NOT NULL,
    body TEXT NOT NULL,
    revision INTEGER NOT NULL,
    UNIQUE (account_key, mode, ticker, position_epoch, generation)
);
CREATE TABLE IF NOT EXISTS protection_operations (
    operation_id TEXT PRIMARY KEY,
    client_order_id TEXT NOT NULL UNIQUE,
    account_key TEXT NOT NULL,
    mode TEXT NOT NULL,
    state TEXT NOT NULL,
    body TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS protection_blocks (
    account_key TEXT NOT NULL,
    mode TEXT NOT NULL,
    reason TEXT NOT NULL,
    PRIMARY KEY (account_key, mode)
);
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
CREATE TABLE IF NOT EXISTS watch_state (
    account_key TEXT NOT NULL,
    mode TEXT NOT NULL,
    last_pass_at REAL NOT NULL,
    last_data_age_seconds REAL,
    consecutive_failures INTEGER NOT NULL,
    notified_failures INTEGER NOT NULL,
    session_date TEXT,
    failure_reason TEXT,
    PRIMARY KEY (account_key, mode)
);
CREATE TABLE IF NOT EXISTS watch_conditions (
    account_key TEXT NOT NULL,
    mode TEXT NOT NULL,
    condition_key TEXT NOT NULL,
    active INTEGER NOT NULL,
    session_date TEXT,
    activated_at REAL,
    observed_at REAL NOT NULL,
    threshold REAL,
    observed_value REAL,
    reason TEXT NOT NULL,
    PRIMARY KEY (account_key, mode, condition_key)
);
CREATE TABLE IF NOT EXISTS watch_actions (
    action_id TEXT PRIMARY KEY,
    account_key TEXT NOT NULL,
    mode TEXT NOT NULL,
    session_date TEXT NOT NULL,
    ticker TEXT NOT NULL,
    action_type TEXT NOT NULL,
    status TEXT NOT NULL,
    intent_id TEXT,
    body TEXT NOT NULL,
    UNIQUE (account_key, mode, session_date, ticker, action_type)
);
CREATE TABLE IF NOT EXISTS event_triggers (
    trigger_id TEXT PRIMARY KEY,
    account_key TEXT NOT NULL,
    mode TEXT NOT NULL,
    ticker TEXT NOT NULL,
    kind TEXT NOT NULL,
    source_id TEXT NOT NULL,
    event_at REAL NOT NULL,
    observed_at REAL NOT NULL,
    observed_session_date TEXT NOT NULL,
    outcome TEXT NOT NULL,
    reason TEXT,
    details_json TEXT NOT NULL,
    job_id TEXT,
    UNIQUE (account_key, mode, kind, source_id)
);
CREATE INDEX IF NOT EXISTS event_triggers_job_idx
    ON event_triggers(job_id, observed_at, trigger_id);
CREATE TABLE IF NOT EXISTS reanalysis_jobs (
    job_id TEXT PRIMARY KEY,
    account_key TEXT NOT NULL,
    mode TEXT NOT NULL,
    ticker TEXT NOT NULL,
    state TEXT NOT NULL,
    enqueued_at REAL NOT NULL,
    started_at REAL,
    completed_at REAL,
    claim_id TEXT,
    claim_until REAL,
    not_before REAL,
    execution_session_date TEXT,
    trade_date TEXT,
    result TEXT,
    reason TEXT,
    intent_id TEXT
);
CREATE UNIQUE INDEX IF NOT EXISTS reanalysis_one_active_ticker_idx
    ON reanalysis_jobs(account_key, mode, ticker)
    WHERE state IN ('queued', 'running');
CREATE INDEX IF NOT EXISTS reanalysis_queue_idx
    ON reanalysis_jobs(account_key, mode, state, enqueued_at);
CREATE TABLE IF NOT EXISTS event_budget_notices (
    account_key TEXT NOT NULL,
    mode TEXT NOT NULL,
    session_date TEXT NOT NULL,
    at REAL NOT NULL,
    PRIMARY KEY (account_key, mode, session_date)
);
CREATE TABLE IF NOT EXISTS event_reanalysis_state (
    account_key TEXT NOT NULL,
    mode TEXT NOT NULL,
    armed_at REAL NOT NULL,
    PRIMARY KEY (account_key, mode)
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
CREATE TABLE IF NOT EXISTS cancellation_requests (
    request_id TEXT PRIMARY KEY,
    account_key TEXT NOT NULL,
    mode TEXT NOT NULL,
    order_id TEXT NOT NULL,
    instrument_isin TEXT NOT NULL,
    state TEXT NOT NULL,
    body TEXT NOT NULL
);
CREATE UNIQUE INDEX IF NOT EXISTS cancellation_one_active_order_idx
    ON cancellation_requests(account_key, mode, order_id)
    WHERE state IN ('pending_approval', 'approved', 'cancel_pending', 'unknown');
CREATE UNIQUE INDEX IF NOT EXISTS cancellation_one_active_order_v2_idx
    ON cancellation_requests(account_key, mode, order_id)
    WHERE state IN ('pending_approval', 'approved', 'denied', 'cancel_pending', 'unknown');
CREATE UNIQUE INDEX IF NOT EXISTS cancellation_one_active_order_v3_idx
    ON cancellation_requests(account_key, mode, order_id)
    WHERE state IN ('pending_approval', 'approved', 'denied', 'approval_expired', 'cancel_pending', 'unknown');
CREATE TABLE IF NOT EXISTS cancellation_approvals (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    request_id TEXT NOT NULL,
    nonce TEXT NOT NULL,
    decision TEXT NOT NULL,
    channel TEXT NOT NULL,
    actor TEXT NOT NULL,
    at REAL NOT NULL,
    UNIQUE(request_id, nonce)
);
CREATE TABLE IF NOT EXISTS decision_journal_events (
    seq INTEGER PRIMARY KEY AUTOINCREMENT,
    scope_type TEXT NOT NULL,
    scope_id TEXT NOT NULL,
    mode TEXT NOT NULL,
    decision_id TEXT NOT NULL,
    event_id TEXT NOT NULL,
    event_type TEXT NOT NULL,
    observed_at REAL NOT NULL,
    payload_json TEXT NOT NULL,
    UNIQUE (scope_type, scope_id, mode, event_id)
);
CREATE INDEX IF NOT EXISTS decision_journal_scope_idx
    ON decision_journal_events(scope_type, scope_id, mode, observed_at, seq);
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


def _valid_execution_date(value) -> str | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = date.fromisoformat(value)
    except ValueError:
        return None
    return value if parsed.isoformat() == value else None


def _legacy_execution_date(boundary, client_order_id: str, now: float) -> str | None:
    if boundary is None:
        return None
    at = boundary["at"]
    if not isinstance(at, (int, float)) or not math.isfinite(at) or at < 0 or at > now:
        return None
    try:
        payload = json.loads(boundary["payload_json"])
        if not isinstance(payload, dict):
            return None
        if "client_order_id" in payload and payload["client_order_id"] != client_order_id:
            return None
        return datetime.fromtimestamp(at, timezone.utc).date().isoformat()
    except (ValueError, OverflowError, OSError):
        return None


def _journal_time(value: str) -> float:
    if not isinstance(value, str):
        raise ValueError("decision journal time must be an ISO timestamp")
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise ValueError("decision journal time must be an ISO timestamp") from None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc).timestamp()


class KillSwitchStatus(BaseModel):
    active: bool
    reason: str | None = None
    activated_by: str | None = None


class ExecutionStore:
    def __init__(self, path: str | Path):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # executescript commits on its own, so the schema is created outside the
        # transactional connect() block. Serialize this short bootstrap because
        # SQLite can return SQLITE_BUSY when two new store objects switch the
        # same database to WAL at once.
        with _SCHEMA_INIT_LOCK:
            conn = sqlite3.connect(self.path, timeout=30)
            try:
                wal_deadline = time.monotonic() + 30
                while True:
                    try:
                        conn.execute("PRAGMA journal_mode=WAL")
                        break
                    except sqlite3.OperationalError as exc:
                        if "locked" not in str(exc).lower() or time.monotonic() >= wal_deadline:
                            raise
                        time.sleep(0.05)
                conn.executescript(_SCHEMA)
                conn.execute("BEGIN IMMEDIATE")
                try:
                    columns = {row[1] for row in conn.execute(
                        "PRAGMA table_info(reanalysis_jobs)"
                    ).fetchall()}
                    if "not_before" not in columns:
                        conn.execute("ALTER TABLE reanalysis_jobs ADD COLUMN not_before REAL")
                    conn.execute("COMMIT")
                except BaseException:
                    conn.execute("ROLLBACK")
                    raise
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

    @staticmethod
    def _decision_scope(scope_type: str, scope_id: str, mode: str) -> tuple[str, str, str]:
        if scope_type not in {"account", "run"}:
            raise ValueError("decision journal scope_type must be account or run")
        if mode not in {"live", "paper", "blind"}:
            raise ValueError("decision journal mode is invalid")
        if not isinstance(scope_id, str) or not scope_id.strip() or len(scope_id) > 160:
            raise ValueError("decision journal scope_id is invalid")
        return scope_type, scope_id.strip(), mode

    def append_decision_record(self, scope_type: str, scope_id: str, mode: str,
                               record: dict) -> bool:
        """Append one immutable decision record; identical replays are idempotent."""
        scope_type, scope_id, mode = self._decision_scope(scope_type, scope_id, mode)
        if not isinstance(record, dict) or not isinstance(record.get("decision_id"), str):
            raise ValueError("decision journal record needs a decision_id")
        forbidden = {"article_body", "body", "session_token", "credentials", "raw_response", "conversation"}

        def contains_forbidden(value):
            if isinstance(value, dict):
                return any(
                    str(key).strip().lower().replace("-", "_") in forbidden
                    or contains_forbidden(item)
                    for key, item in value.items()
                )
            if isinstance(value, list):
                return any(contains_forbidden(item) for item in value)
            return False

        if contains_forbidden(record):
            raise ValueError("decision journal record contains forbidden content")
        decision_id = record["decision_id"].strip()
        if not decision_id or len(decision_id) > 80:
            raise ValueError("decision journal decision_id is invalid")
        decision_at = _journal_time(record.get("as_of"))
        observed_at = _journal_time(record.get("created_at"))
        if decision_at > observed_at:
            raise ValueError("decision journal decision time cannot be after its creation time")
        event_id = f"decision:{decision_id}"
        payload_json = json.dumps(record, sort_keys=True, separators=(",", ":"), ensure_ascii=False)
        if len(payload_json.encode("utf-8")) > 16000:
            raise ValueError("decision journal record exceeds the storage size limit")
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT payload_json FROM decision_journal_events WHERE scope_type=? AND scope_id=? "
                "AND mode=? AND event_id=?",
                (scope_type, scope_id, mode, event_id),
            ).fetchone()
            if existing is not None:
                if existing["payload_json"] != payload_json:
                    raise ValueError("decision_id already exists with different content")
                return False
            conn.execute(
                "INSERT INTO decision_journal_events "
                "(scope_type,scope_id,mode,decision_id,event_id,event_type,observed_at,payload_json) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (scope_type, scope_id, mode, decision_id, event_id, "decision", observed_at, payload_json),
            )
        return True

    def append_decision_outcome(self, scope_type: str, scope_id: str, mode: str,
                                decision_id: str, outcome: str, observed_at: str) -> bool:
        """Append an outcome observation without rewriting the decision event."""
        scope_type, scope_id, mode = self._decision_scope(scope_type, scope_id, mode)
        allowed = {"pending", "filled", "partially_filled", "expired", "canceled", "rejected", "unknown"}
        if outcome not in allowed or not isinstance(decision_id, str) or not decision_id.strip():
            raise ValueError("decision journal outcome is invalid")
        observed = _journal_time(observed_at)
        canonical_time = datetime.fromtimestamp(observed, timezone.utc).isoformat().replace("+00:00", "Z")
        event_id = f"outcome:{decision_id.strip()}:{canonical_time}"
        payload_json = json.dumps({"outcome": outcome}, sort_keys=True, separators=(",", ":"))
        with self.connect() as conn:
            exists = conn.execute(
                "SELECT payload_json FROM decision_journal_events WHERE scope_type=? AND scope_id=? AND mode=? "
                "AND decision_id=? AND event_type='decision'",
                (scope_type, scope_id, mode, decision_id.strip()),
            ).fetchone()
            if exists is None:
                raise ValueError("decision journal outcome has no decision record")
            decision = json.loads(exists["payload_json"])
            if observed < _journal_time(decision.get("as_of")):
                raise ValueError("decision journal outcome cannot be observed before its decision")
            prior = conn.execute(
                "SELECT payload_json FROM decision_journal_events WHERE scope_type=? AND scope_id=? "
                "AND mode=? AND event_id=?",
                (scope_type, scope_id, mode, event_id),
            ).fetchone()
            if prior is not None:
                if prior["payload_json"] != payload_json:
                    raise ValueError("decision journal outcome event conflicts with an existing event")
                return False
            conn.execute(
                "INSERT INTO decision_journal_events "
                "(scope_type,scope_id,mode,decision_id,event_id,event_type,observed_at,payload_json) "
                "VALUES (?,?,?,?,?,?,?,?)",
                (scope_type, scope_id, mode, decision_id.strip(), event_id, "outcome", observed, payload_json),
            )
        return True

    def list_decision_records(self, scope_type: str, scope_id: str, mode: str,
                              *, as_of: str) -> list[dict]:
        """Materialize immutable decisions plus only outcomes observed by ``as_of``."""
        scope_type, scope_id, mode = self._decision_scope(scope_type, scope_id, mode)
        cutoff = _journal_time(as_of)
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM decision_journal_events WHERE scope_type=? AND scope_id=? AND mode=? "
                "AND observed_at<=? ORDER BY observed_at,seq",
                (scope_type, scope_id, mode, cutoff),
            ).fetchall()
        records: dict[str, dict] = {}
        for row in rows:
            if row["event_type"] == "decision":
                record = json.loads(row["payload_json"])
                if _journal_time(record.get("as_of")) <= cutoff:
                    records[row["decision_id"]] = record
            elif row["event_type"] == "outcome" and row["decision_id"] in records:
                records[row["decision_id"]]["outcome"] = json.loads(row["payload_json"])["outcome"]
        return sorted(records.values(), key=lambda item: (item["as_of"], item["decision_id"]), reverse=True)

    _EXIT_IMMUTABLE = (
        'exit_id', 'account_key', 'mode', 'intent_id', 'client_order_id', 'run_id',
        'ticker', 'instrument_isin', 'exchange_id', 'execution_date', 'qty', 'limit_price',
        'order_type', 'protocol', 'floor', 'policy_pct',
        'pass_interval_seconds', 'prepared_at', 'session_close', 'parents', 'stops',
    )
    _EXIT_STATES = {'prepared', 'canceling', 'submitting', 'unknown', 'restoring', 'complete', 'aborted'}

    @classmethod
    def _exit_json(cls, record):
        frozen = {key: record[key] for key in cls._EXIT_IMMUTABLE if key in record}
        if record['mode'] not in {'paper', 'live'} or record['state'] not in cls._EXIT_STATES:
            raise ValueError('post_fill_exit_invalid_state')
        for key in ('exit_id', 'account_key', 'intent_id', 'client_order_id', 'run_id', 'ticker'):
            if not isinstance(record[key], str) or not record[key].strip():
                raise ValueError('post_fill_exit_invalid_identity')
        if type(record['qty']) is not int or record['qty'] <= 0:
            raise ValueError('post_fill_exit_invalid_qty')
        for key in ('limit_price', 'floor', 'policy_pct', 'pass_interval_seconds', 'prepared_at', 'session_close'):
            if type(record[key]) not in (int, float) or not math.isfinite(record[key]) or record[key] <= 0:
                raise ValueError('post_fill_exit_invalid_' + key)
        if not 0 < record['policy_pct'] < 100 or _valid_execution_date(record['execution_date']) is None:
            raise ValueError('post_fill_exit_invalid_policy')
        sources = record['parents'] + record['stops']
        if len({source['id'] for source in sources}) != len(sources):
            raise ValueError('post_fill_exit_duplicate_source')
        for source in sources:
            BrokerOrder.model_validate(source)
        if record.get('dispatch_started') not in (None, False, True):
            raise ValueError('post_fill_exit_invalid_dispatch')
        return json.dumps(record, sort_keys=True, allow_nan=False), hashlib.sha256(
            json.dumps(frozen, sort_keys=True, allow_nan=False).encode()).hexdigest()

    @classmethod
    def _exit_row(cls, row):
        if row is None:
            return None
        record = json.loads(row['body'])
        _, digest = cls._exit_json(record)
        if digest != row['freeze_hash'] or any(record[k] != row[k] for k in
                ('exit_id', 'account_key', 'mode', 'client_order_id', 'state', 'revision')):
            raise ValueError('post_fill_exit_journal_corrupt')
        return record

    def has_post_fill_exits(self, mode):
        with self.connect() as conn:
            return conn.execute('SELECT 1 FROM post_fill_exits WHERE mode=? LIMIT 1', (mode,)).fetchone() is not None

    def get_post_fill_exit(self, exit_id):
        with self.connect() as conn:
            row = conn.execute('SELECT * FROM post_fill_exits WHERE exit_id=?', (exit_id,)).fetchone()
        return self._exit_row(row)

    def list_post_fill_exits(self, account_key, mode):
        with self.connect() as conn:
            rows = conn.execute('SELECT * FROM post_fill_exits WHERE account_key=? AND mode=? ORDER BY rowid',
                                (account_key, mode)).fetchall()
        return [self._exit_row(row) for row in rows]

    def save_post_fill_exit(self, record, expected_revision=None):
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 0):
            raise ValueError('post_fill_exit_invalid_revision')
        body = dict(record, revision=0 if expected_revision is None else expected_revision + 1)
        serialized, digest = self._exit_json(body)
        with self.connect() as conn:
            if expected_revision is None:
                if body['state'] != 'prepared' or body.get('dispatch_started'):
                    raise ValueError('post_fill_exit_must_start_prepared')
                try:
                    conn.execute('INSERT INTO post_fill_exits VALUES (?,?,?,?,?,?,?,?)',
                        (body['exit_id'], body['account_key'], body['mode'], body['client_order_id'],
                         body['state'], serialized, digest, body['revision']))
                    return True
                except sqlite3.IntegrityError:
                    return False
            existing = self._exit_row(conn.execute('SELECT * FROM post_fill_exits WHERE exit_id=?',
                                                  (body['exit_id'],)).fetchone())
            if existing is None:
                return False
            if any(existing.get(k) != body.get(k) for k in self._EXIT_IMMUTABLE):
                raise ValueError('post_fill_exit_request_immutable')
            if existing['revision'] != expected_revision:
                return False
            if existing['state'] in {'complete', 'aborted'} and body != existing | {'revision': body['revision']}:
                raise ValueError('post_fill_exit_terminal_transition')
            if body.get('last_filled_qty', 0) < existing.get('last_filled_qty', 0):
                raise ValueError('post_fill_exit_fill_regression')
            if existing.get('broker_order_id') and body.get('broker_order_id') != existing['broker_order_id']:
                raise ValueError('post_fill_exit_broker_identity_immutable')
            if existing.get('dispatch_started') and not body.get('dispatch_started'):
                raise ValueError('post_fill_exit_dispatch_immutable')
            if (body['state'] != existing['state'] and body['state'] in {'prepared', 'canceling', 'submitting'}
                    and existing['state'] not in {'prepared', 'canceling'}):
                remainder_cancel = (
                    body['state'] == 'canceling'
                    and existing['state'] == 'unknown'
                    and existing.get('dispatch_started') is True
                    and existing.get('protocol') == 'serial_cancel'
                    and existing.get('exit_cancel_requested_at') is None
                    and type(body.get('exit_cancel_requested_at')) in (int, float)
                    and body['exit_cancel_requested_at'] > 0
                )
                if not remainder_cancel:
                    raise ValueError('post_fill_exit_resubmit_forbidden')
            for identity, attempt in existing.get('cancellations', {}).items():
                current = body.get('cancellations', {}).get(identity)
                if (current is None or current.get('requested_at') != attempt.get('requested_at')
                        or ('confirmed_at' in attempt and current != attempt)):
                    raise ValueError('post_fill_exit_cancel_attempt_immutable')
            return conn.execute('UPDATE post_fill_exits SET state=?,body=?,revision=? WHERE exit_id=? AND revision=?',
                (body['state'], serialized, body['revision'], body['exit_id'], expected_revision)).rowcount == 1

    _POST_FILL_IMMUTABLE = (
        "post_fill_id", "account_key", "mode", "intent_id", "client_order_id", "run_id",
        "ticker", "qty", "limit_price", "execution_date", "session_close", "expires_at",
        "expiry_offset_minutes", "policy_pct", "pass_interval_seconds", "tighter_stop", "prepared_at", "pre_entry_qty",
    )

    @classmethod
    def _post_fill_json(cls, record):
        frozen = {key: record[key] for key in cls._POST_FILL_IMMUTABLE}
        if record['mode'] not in {'paper', 'live'} or record['state'] not in {'submitting', 'unknown', 'observing', 'terminal', 'failed'}:
            raise ValueError('post_fill_invalid_state')
        for key in ('post_fill_id', 'account_key', 'intent_id', 'client_order_id', 'ticker', 'run_id'):
            if not isinstance(record[key], str) or not record[key].strip():
                raise ValueError('post_fill_invalid_identity')
        pre_qty = record['pre_entry_qty']
        if type(pre_qty) not in (int, float) or not math.isfinite(pre_qty) or pre_qty < 0 or int(pre_qty) != pre_qty:
            raise ValueError('post_fill_invalid_pre_entry_qty')
        if type(record['qty']) is not int or record['qty'] <= 0:
            raise ValueError('post_fill_invalid_qty')
        for key in ('limit_price', 'session_close', 'expires_at', 'policy_pct', 'pass_interval_seconds', 'prepared_at'):
            if type(record[key]) not in (int, float) or not math.isfinite(record[key]) or record[key] <= 0:
                raise ValueError('post_fill_invalid_' + key)
        if (record['expires_at'] != record['session_close'] - record['expiry_offset_minutes'] * 60
                or not 0 < record['policy_pct'] < 100 or _valid_execution_date(record['execution_date']) is None):
            raise ValueError('post_fill_invalid_frozen_policy')
        if record['tighter_stop'] is not None and (type(record['tighter_stop']) not in (int, float)
                or not math.isfinite(record['tighter_stop']) or record['tighter_stop'] <= 0):
            raise ValueError('post_fill_invalid_tighter_stop')
        if record['state'] in {'observing', 'terminal'}:
            try:
                order = BrokerOrder.model_validate(record.get('last_parent'))
                if (order.id != record['broker_order_id'] or order.client_order_id != record['client_order_id']
                        or order.symbol != record['ticker'] or order.side != 'buy' or order.qty != record['qty']
                        or order.limit_price != record['limit_price'] or order.order_type != 'limit'
                        or order.time_in_force != 'gtc' or order.order_class != 'simple'
                        or order.parent_order_id is not None or order.legs
                        or not math.isfinite(order.filled_qty) or not 0 <= order.filled_qty <= order.qty
                        or (order.status == 'filled' and order.filled_qty != order.qty)
                        or (record['state'] == 'terminal' and order.status not in TERMINAL_ORDER_STATUSES)):
                    raise ValueError('post_fill_parent_proof_mismatch')
            except (ValueError, TypeError, KeyError) as exc:
                raise ValueError('post_fill_parent_proof_invalid') from exc
        return json.dumps(record, sort_keys=True, allow_nan=False), hashlib.sha256(
            json.dumps(frozen, sort_keys=True, allow_nan=False).encode()).hexdigest()

    @classmethod
    def _post_fill_row(cls, row):
        if row is None:
            return None
        record = json.loads(row['body'])
        _, digest = cls._post_fill_json(record)
        if digest != row['freeze_hash'] or any(record[k] != row[k] for k in
                ('post_fill_id', 'account_key', 'mode', 'client_order_id', 'state', 'revision')):
            raise ValueError('post_fill_journal_corrupt')
        return record

    def has_post_fills(self, mode):
        """Unknown-account callers cannot safely discard a mode's durable history."""
        with self.connect() as conn:
            return conn.execute('SELECT 1 FROM post_fill_entries WHERE mode=? LIMIT 1', (mode,)).fetchone() is not None

    def list_post_fills(self, account_key, mode):
        with self.connect() as conn:
            rows = conn.execute('SELECT * FROM post_fill_entries WHERE account_key=? AND mode=? ORDER BY rowid',
                                (account_key, mode)).fetchall()
        return [self._post_fill_row(row) for row in rows]

    def get_post_fill(self, post_fill_id):
        with self.connect() as conn:
            row = conn.execute('SELECT * FROM post_fill_entries WHERE post_fill_id=?', (post_fill_id,)).fetchone()
        return self._post_fill_row(row)

    def save_post_fill(self, record, expected_revision=None):
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 0):
            raise ValueError('post_fill_invalid_revision')
        body = dict(record, revision=0 if expected_revision is None else expected_revision + 1)
        serialized, digest = self._post_fill_json(body)
        with self.connect() as conn:
            if expected_revision is None:
                if body['state'] != 'submitting':
                    raise ValueError('post_fill_must_start_submitting')
                try:
                    conn.execute('INSERT INTO post_fill_entries VALUES (?, ?, ?, ?, ?, ?, ?, ?)',
                        (body['post_fill_id'], body['account_key'], body['mode'], body['client_order_id'],
                         body['state'], serialized, digest, body['revision']))
                    return True
                except sqlite3.IntegrityError:
                    return False
            row = conn.execute('SELECT * FROM post_fill_entries WHERE post_fill_id=?', (body['post_fill_id'],)).fetchone()
            if row is None:
                return False
            existing = self._post_fill_row(row)
            if any(body[k] != existing[k] for k in self._POST_FILL_IMMUTABLE):
                raise ValueError('post_fill_identity_policy_immutable')
            if existing['revision'] != expected_revision:
                return False
            if existing['state'] in {'terminal', 'failed'} and body['state'] != existing['state']:
                raise ValueError('post_fill_terminal_transition')
            if body['state'] == 'submitting' and existing['state'] != 'submitting':
                raise ValueError('post_fill_resubmit_forbidden')
            return conn.execute('UPDATE post_fill_entries SET state=?,body=?,revision=? WHERE post_fill_id=? AND revision=?',
                (body['state'], serialized, body['revision'], body['post_fill_id'], expected_revision)).rowcount == 1

    # Entry cancellations never enter the StopSpec operation journal.
    _ENTRY_IMMUTABLE = (
        "lifecycle_id", "account_key", "mode", "intent_id", "client_order_id",
        "broker_order_id", "ticker", "qty", "limit_price", "execution_date",
        "session_close", "expires_at", "expiry_offset_minutes", "adoption_source",
        "policy_pct", "request",
    )
    _ENTRY_TRANSITIONS = {
        "observing": {"prepared", "confirm_pending", "unknown"},
        "prepared": {"cancel_requesting", "confirm_pending", "unknown"},
        "cancel_requesting": {"prepared", "confirm_pending", "unknown"},
        "confirm_pending": {"confirm_pending", "unknown", "terminal"},
        "unknown": {"confirm_pending", "unknown", "terminal"},
        "terminal": set(),
    }

    @classmethod
    def _entry_json(cls, record):
        if not isinstance(record, dict):
            raise ValueError("entry lifecycle must be an object")
        for key in cls._ENTRY_IMMUTABLE:
            if key not in record:
                raise ValueError("entry lifecycle missing " + key)
        for key in ("lifecycle_id", "account_key", "intent_id", "client_order_id",
                    "broker_order_id", "ticker"):
            if not isinstance(record[key], str) or not record[key].strip():
                raise ValueError("entry lifecycle invalid " + key)
        if record["mode"] not in {"paper", "live"} or record["state"] not in cls._ENTRY_TRANSITIONS:
            raise ValueError("entry lifecycle invalid mode/state")
        if type(record["qty"]) is not int or record["qty"] <= 0:
            raise ValueError("entry lifecycle whole quantity required")
        for key in ("session_close", "expires_at", "limit_price", "policy_pct"):
            if type(record[key]) not in (int, float) or not math.isfinite(record[key]) or record[key] <= 0:
                raise ValueError("entry lifecycle invalid " + key)
        offset = record["expiry_offset_minutes"]
        if type(offset) not in (int, float) or not math.isfinite(offset) or not 0 <= offset <= 390:
            raise ValueError("entry lifecycle invalid expiry_offset_minutes")
        if record["policy_pct"] >= 100:
            raise ValueError("entry lifecycle invalid policy_pct")
        if _valid_execution_date(record["execution_date"]) is None:
            raise ValueError("entry lifecycle invalid execution date")
        if (record["expires_at"] != record["session_close"] - record["expiry_offset_minutes"] * 60
                or record["adoption_source"] not in {"observed_session_adoption", "post_fill_journal"}):
            raise ValueError("entry lifecycle invalid frozen deadline")
        expected_request = {"broker_order_id": record["broker_order_id"],
                            "client_order_id": record["client_order_id"], "kind": "cancel_simple_parent"}
        if record["request"] != expected_request:
            raise ValueError("entry lifecycle cancel request mismatch")
        if type(record.get("revision")) is not int or record["revision"] < 0:
            raise ValueError("entry lifecycle invalid revision")
        if record["state"] == "terminal":
            order = BrokerOrder.model_validate(record.get("terminal_result"))
            if (order.id != record["broker_order_id"] or order.client_order_id != record["client_order_id"]
                    or order.symbol != record["ticker"] or order.side != "buy"
                    or order.qty != record["qty"] or order.limit_price != record["limit_price"]
                    or order.order_type != "limit" or order.time_in_force != "gtc"
                    or order.order_class != "simple" or order.parent_order_id is not None or order.legs
                    or order.status not in TERMINAL_ORDER_STATUSES
                    or not math.isfinite(order.filled_qty) or not 0 <= order.filled_qty <= order.qty
                    or (order.status == "filled" and order.filled_qty != order.qty)
                    or type(record.get("confirmed_at")) not in (int, float)
                    or not math.isfinite(record["confirmed_at"]) or record["confirmed_at"] <= 0):
                raise ValueError("entry lifecycle terminal proof mismatch")
        serialized = json.dumps(record, sort_keys=True, allow_nan=False)
        frozen = json.dumps({k: record[k] for k in cls._ENTRY_IMMUTABLE}, sort_keys=True, allow_nan=False)
        return serialized, hashlib.sha256(frozen.encode()).hexdigest()

    @classmethod
    def _entry_row(cls, row):
        if row is None:
            return None
        body = json.loads(row["body"])
        _, frozen_hash = cls._entry_json(body)
        if frozen_hash != row["freeze_hash"] or any(body[key] != row[key] for key in
                ("lifecycle_id", "account_key", "mode", "client_order_id", "state", "revision")):
            raise ValueError("entry lifecycle corrupt body/columns")
        return body

    def get_entry_lifecycle(self, lifecycle_id):
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM entry_lifecycles WHERE lifecycle_id = ?", (lifecycle_id,)).fetchone()
        return self._entry_row(row)

    def list_entry_lifecycles(self, account_key, mode):
        with self.connect() as conn:
            rows = conn.execute("SELECT * FROM entry_lifecycles WHERE account_key = ? AND mode = ? ORDER BY rowid",
                                (account_key, mode)).fetchall()
        return [self._entry_row(row) for row in rows]

    def save_entry_lifecycle(self, record, expected_revision=None):
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 0):
            raise ValueError("expected_revision must be a nonnegative integer")
        body = dict(record, revision=0 if expected_revision is None else expected_revision + 1)
        serialized, frozen_hash = self._entry_json(body)
        with self.connect() as conn:
            if expected_revision is None:
                if body["state"] != "observing":
                    raise ValueError("entry lifecycle must start observing")
                try:
                    conn.execute("INSERT INTO entry_lifecycles VALUES (?, ?, ?, ?, ?, ?, ?, ?)",
                                 (body["lifecycle_id"], body["account_key"], body["mode"], body["client_order_id"],
                                  body["state"], serialized, frozen_hash, body["revision"]))
                    return True
                except sqlite3.IntegrityError:
                    return False
            row = conn.execute("SELECT * FROM entry_lifecycles WHERE lifecycle_id = ?", (body["lifecycle_id"],)).fetchone()
            if row is None:
                return False
            existing = self._entry_row(row)
            if any(body[key] != existing[key] for key in self._ENTRY_IMMUTABLE):
                raise ValueError("entry lifecycle identity/deadline/request is immutable")
            if existing["revision"] != expected_revision:
                return False
            if (existing["state"] == "cancel_requesting" and body["state"] == "prepared"
                    and body.get("reason") != "proven_not_sent"):
                raise ValueError("entry lifecycle retry requires proven_not_sent")
            if body["state"] not in self._ENTRY_TRANSITIONS[existing["state"]]:
                raise ValueError("entry lifecycle invalid transition")
            return conn.execute("UPDATE entry_lifecycles SET state = ?, body = ?, revision = ? WHERE lifecycle_id = ? AND revision = ?",
                                (body["state"], serialized, body["revision"], body["lifecycle_id"], expected_revision)).rowcount == 1

    # --- protection state (caller owns execution_lock) ---------------------

    _PROTECTION_IDENTITY = (
        "protection_id", "account_key", "mode", "ticker", "position_epoch", "generation",
    )
    _OPERATION_IDENTITY = (
        "operation_id", "client_order_id", "account_key", "mode", "protection_id", "generation", "kind",
    )
    _PROTECTION_SAFE_STATES = ("active", "terminal")
    _OPERATION_FINISHED_STATES = ("confirmed", "failed", "terminal", "cancelled")

    @staticmethod
    def _protection_json(record: dict, identity: tuple[str, ...]) -> str:
        if not isinstance(record, dict):
            raise ValueError("protection data must be an object")
        for key in (*identity, "state"):
            value = record.get(key)
            if key == "generation":
                if type(value) is not int or value < 0:
                    raise ValueError("generation must be a nonnegative integer")
            elif not isinstance(value, str) or not value.strip():
                raise ValueError(f"missing or invalid protection field: {key}")
        return json.dumps(record, allow_nan=False, sort_keys=True)

    @classmethod
    def _protection_row(cls, row, *, operation: bool = False) -> dict | None:
        if row is None:
            return None
        record = json.loads(row["body"])
        identity = cls._OPERATION_IDENTITY if operation else cls._PROTECTION_IDENTITY
        cls._protection_json(record, identity)
        # Columns are the transactional source of truth, but discrepancies in
        # the journal body are corruption, not permission to rewrite history.
        columns = frozenset(row.keys())
        for key in (*identity, "state"):
            if key in columns and record[key] != row[key]:
                raise ValueError(f"protection body disagrees with column: {key}")
        if not operation:
            record["revision"] = row["revision"]
        return record

    def list_protections(self, account_key: str, mode: str) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM protections WHERE account_key = ? AND mode = ? ORDER BY rowid",
                (account_key, mode),
            ).fetchall()
        return [self._protection_row(row) for row in rows]

    def get_protection(self, protection_id: str) -> dict | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM protections WHERE protection_id = ?",
                               (protection_id,)).fetchone()
        return self._protection_row(row)

    def save_protection(self, record: dict, expected_revision: int | None = None) -> bool:
        """Insert at revision zero or update once from the supplied revision.

        Generation belongs to the immutable identity: replacements insert a
        new generation rather than changing an existing journal identity.
        """
        body = dict(record)
        self._protection_json(body, self._PROTECTION_IDENTITY)
        if expected_revision is not None and (type(expected_revision) is not int or expected_revision < 0):
            raise ValueError("expected_revision must be a nonnegative integer")
        revision = 0 if expected_revision is None else expected_revision + 1
        body["revision"] = revision
        serialized = self._protection_json(body, self._PROTECTION_IDENTITY)
        with self.connect() as conn:
            if expected_revision is None:
                try:
                    conn.execute(
                        "INSERT INTO protections "
                        "(protection_id, account_key, mode, ticker, position_epoch, generation, state, body, revision) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                        (*[body[key] for key in self._PROTECTION_IDENTITY], body["state"], serialized, revision),
                    )
                except sqlite3.IntegrityError:
                    return False
                return True
            row = conn.execute("SELECT * FROM protections WHERE protection_id = ?",
                               (body["protection_id"],)).fetchone()
            if row is None or row["revision"] != expected_revision:
                return False
            existing = self._protection_row(row)
            if any(existing[key] != body[key] for key in self._PROTECTION_IDENTITY):
                raise ValueError("protection identity is immutable")
            return conn.execute(
                "UPDATE protections SET state = ?, body = ?, revision = ? "
                "WHERE protection_id = ? AND revision = ?",
                (body["state"], serialized, revision, body["protection_id"], expected_revision),
            ).rowcount == 1

    def prepare_protection_operation(self, operation: dict) -> bool:
        """Durably prepare once; duplicates never replace a serialized request."""
        serialized = self._protection_json(operation, self._OPERATION_IDENTITY)
        with self.connect() as conn:
            try:
                conn.execute(
                    "INSERT INTO protection_operations "
                    "(operation_id, client_order_id, account_key, mode, state, body) VALUES (?, ?, ?, ?, ?, ?)",
                    (operation["operation_id"], operation["client_order_id"], operation["account_key"],
                     operation["mode"], operation["state"], serialized),
                )
            except sqlite3.IntegrityError:
                return False
        return True

    def get_protection_operation(self, operation_id: str) -> dict | None:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM protection_operations WHERE operation_id = ?",
                               (operation_id,)).fetchone()
        return self._protection_row(row, operation=True)

    def list_protection_operations(self, account_key: str, mode: str,
                                   unfinished_only: bool = True) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM protection_operations WHERE account_key = ? AND mode = ? ORDER BY rowid",
                (account_key, mode),
            ).fetchall()
        records = [self._protection_row(row, operation=True) for row in rows]
        return [record for record in records
                if not unfinished_only or record["state"] not in self._OPERATION_FINISHED_STATES]

    def update_protection_operation(self, operation_id: str, expected_state: str,
                                    new_state: str, updates: dict | None = None) -> bool:
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM protection_operations WHERE operation_id = ? AND state = ?",
                               (operation_id, expected_state)).fetchone()
            if row is None:
                return False
            existing = self._protection_row(row, operation=True)
            body = existing | (updates or {}) | {"state": new_state}
            # Request and identity must survive unknown-result recovery exactly.
            if any(existing.get(key) != body.get(key)
                   for key in (*self._OPERATION_IDENTITY, "request", "serialized_request", "expected_revision")):
                raise ValueError("operation identity and request are immutable")
            serialized = self._protection_json(body, self._OPERATION_IDENTITY)
            return conn.execute(
                "UPDATE protection_operations SET state = ?, body = ? WHERE operation_id = ? AND state = ?",
                (new_state, serialized, operation_id, expected_state),
            ).rowcount == 1

    def _protection_scope_complete(self, conn, account_key: str, mode: str) -> bool:
        protections = conn.execute(
            "SELECT * FROM protections WHERE account_key = ? AND mode = ?", (account_key, mode),
        ).fetchall()
        operations = conn.execute(
            "SELECT * FROM protection_operations WHERE account_key = ? AND mode = ?", (account_key, mode),
        ).fetchall()
        entries = conn.execute(
            "SELECT * FROM entry_lifecycles WHERE account_key = ? AND mode = ?", (account_key, mode),
        ).fetchall()
        try:
            exits = [self._exit_row(row) for row in conn.execute(
                'SELECT * FROM post_fill_exits WHERE account_key=? AND mode=?', (account_key, mode)).fetchall()]
            if any(row['state'] not in {'complete', 'aborted'} for row in exits):
                return False
            post_fills = [self._post_fill_row(row) for row in conn.execute(
                'SELECT * FROM post_fill_entries WHERE account_key=? AND mode=?', (account_key, mode)).fetchall()]
            if any(r['state'] not in {'observing', 'terminal', 'failed'} for r in post_fills):
                return False
            if any(r['state'] in {'observing', 'terminal'} and not any(
                    e['client_order_id'] == r['client_order_id'] for e in entries) for r in post_fills):
                return False
            entry_records = [self._entry_row(row) for row in entries]
            entry_safe = all(record["state"] == "terminal" or
                             (record["state"] == "observing" and time.time() < record["expires_at"])
                             for record in entry_records)
            return (entry_safe and all(self._protection_row(row)["state"] in self._PROTECTION_SAFE_STATES
                        for row in protections)
                    and all(self._protection_row(row, operation=True)["state"]
                            in self._OPERATION_FINISHED_STATES for row in operations))
        except (ValueError, TypeError, KeyError):
            return False

    def protection_blocked(self, account_key: str, mode: str) -> bool:
        with self.connect() as conn:
            if conn.execute(
                "SELECT 1 FROM protection_blocks "
                "WHERE account_key IN (?, '*') AND mode IN (?, 'unknown', '*')",
                (account_key, mode),
            ).fetchone():
                return True
            return not self._protection_scope_complete(conn, account_key, mode)

    def clear_protection_block_if_complete(self, account_key: str, mode: str) -> bool:
        """Clear validated observation blocks only with a complete local journal.

        Caller must first verify fresh, complete broker observations and every
        position's coverage while owning execution_lock. Checking journal state
        and deleting recovered scoped/global blocks share one SQLite transaction.
        """
        if account_key == "*" or mode in ("*", "unknown"):
            return False
        with self.connect() as conn:
            if not self._protection_scope_complete(conn, account_key, mode):
                return False
            conn.execute(
                "DELETE FROM protection_blocks "
                "WHERE account_key IN (?, '*') AND mode IN (?, 'unknown', '*')",
                (account_key, mode),
            )
            return True

    def set_protection_block(self, account_key: str, mode: str, reason: str | None) -> None:
        with self.connect() as conn:
            if reason is None:
                conn.execute("DELETE FROM protection_blocks WHERE account_key = ? AND mode = ?",
                             (account_key, mode))
            else:
                conn.execute(
                    "INSERT INTO protection_blocks (account_key, mode, reason) VALUES (?, ?, ?) "
                    "ON CONFLICT (account_key, mode) DO UPDATE SET reason = excluded.reason",
                    (account_key, mode, reason),
                )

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

    def has_manual_approval(self, intent: OrderIntent) -> bool:
        """Require the human decision for this exact queue nonce, including after reopen."""
        if not intent.nonce:
            return False
        with self.connect() as conn:
            row = conn.execute(
                "SELECT approvals.decision, approvals.channel, approvals.actor, approvals.at, intents.body "
                "FROM approvals JOIN intents USING (intent_id) WHERE intent_id=? AND nonce=?",
                (intent.intent_id, intent.nonce)).fetchone()
        if row is None:
            return False
        queued = OrderIntent.model_validate_json(row["body"])
        return bool(queued.nonce == intent.nonce and queued.expires_at is not None
                    and math.isfinite(row["at"]) and 0 < row["at"] <= queued.expires_at
                    and row["decision"] == "approve" and row["channel"]
                    and row["channel"] != "expiry" and row["actor"] and row["actor"] != "system")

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

    @staticmethod
    def _cancellation_row(row) -> dict:
        return CancellationRequest.model_validate_json(row["body"]).model_dump(mode="json")

    def create_cancellation_request(self, request: CancellationRequest | dict) -> dict:
        """Append one scoped cancellation request, idempotent while active."""
        validated = request if isinstance(request, CancellationRequest) else CancellationRequest.model_validate(request)
        body = validated.model_dump_json()
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT request_id, body FROM cancellation_requests WHERE account_key=? AND mode=? AND order_id=? "
                "AND state IN ('pending_approval', 'approved', 'denied', 'approval_expired', 'cancel_pending', 'unknown')",
                (validated.account_key, validated.mode, validated.order_id),
            ).fetchone()
            if existing is not None:
                previous = CancellationRequest.model_validate_json(existing["body"])
                if previous.state not in {"denied", "approval_expired"}:
                    return previous.model_dump(mode="json")
                superseded = previous.model_copy(update={
                    "state": "superseded", "reason": "fresh_owner_approval_requested",
                })
                conn.execute(
                    "UPDATE cancellation_requests SET state='superseded', body=? WHERE request_id=?",
                    (superseded.model_dump_json(), existing["request_id"]),
                )
            try:
                conn.execute(
                    "INSERT INTO cancellation_requests "
                    "(request_id, account_key, mode, order_id, instrument_isin, state, body) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?)",
                    (validated.request_id, validated.account_key, validated.mode, validated.order_id,
                     validated.instrument_isin, validated.state, body),
                )
            except sqlite3.IntegrityError:
                existing = conn.execute(
                    "SELECT body FROM cancellation_requests WHERE account_key=? AND mode=? AND order_id=? "
                    "AND state IN ('pending_approval', 'approved', 'denied', 'approval_expired', 'cancel_pending', 'unknown')",
                    (validated.account_key, validated.mode, validated.order_id),
                ).fetchone()
                if existing is None:
                    raise
                return CancellationRequest.model_validate_json(existing["body"]).model_dump(mode="json")
        return validated.model_dump(mode="json")

    def get_cancellation_request(self, request_id: str) -> dict | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT body FROM cancellation_requests WHERE request_id=?", (request_id,),
            ).fetchone()
        return self._cancellation_row(row) if row is not None else None

    def list_pending_cancellation_requests(self) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT body FROM cancellation_requests WHERE state='pending_approval' ORDER BY rowid"
            ).fetchall()
        return [self._cancellation_row(row) for row in rows]

    def list_active_cancellation_requests(self) -> list[dict]:
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT body FROM cancellation_requests WHERE state IN "
                "('pending_approval', 'approved', 'denied', 'approval_expired', 'cancel_pending', 'unknown') "
                "ORDER BY rowid"
            ).fetchall()
        return [self._cancellation_row(row) for row in rows]

    def active_cancellation_for_instrument(
        self, instrument_isin: str, account_key: str, mode: str,
    ) -> dict | None:
        with self.connect() as conn:
            row = conn.execute(
                "SELECT body FROM cancellation_requests WHERE instrument_isin=? AND account_key=? AND mode=? "
                "AND state IN ('pending_approval', 'approved', 'denied', 'approval_expired', 'cancel_pending', 'unknown') "
                "ORDER BY rowid DESC LIMIT 1",
                (instrument_isin.upper(), account_key, mode),
            ).fetchone()
        return self._cancellation_row(row) if row is not None else None

    def decide_cancellation_request(
        self, request_id: str, decision: str, *, actor: str, channel: str = "cli",
        nonce: str | None = None, now: float | None = None,
    ) -> tuple[bool, str]:
        """Approve/reject one pending cancellation exactly once and by its nonce."""
        if decision not in {"approve", "reject"}:
            return False, "bad_decision"
        if not isinstance(actor, str) or not actor.strip() or actor == "system":
            return False, "invalid_actor"
        instant = time.time() if now is None else now
        with self.connect() as conn:
            row = conn.execute(
                "SELECT state, body FROM cancellation_requests WHERE request_id=?", (request_id,),
            ).fetchone()
            if row is None:
                return False, "unknown_request"
            if row["state"] != "pending_approval":
                return False, "not_pending"
            request = CancellationRequest.model_validate_json(row["body"])
            if nonce is not None and nonce != request.nonce:
                return False, "bad_nonce"
            if instant > request.expires_at.timestamp():
                expired = request.model_copy(update={"state": "approval_expired", "reason": "approval_expired"})
                conn.execute(
                    "UPDATE cancellation_requests SET state='approval_expired', body=? WHERE request_id=? "
                    "AND state='pending_approval'",
                    (expired.model_dump_json(), request_id),
                )
                return False, "expired"
            try:
                conn.execute(
                    "INSERT INTO cancellation_approvals "
                    "(request_id, nonce, decision, channel, actor, at) VALUES (?, ?, ?, ?, ?, ?)",
                    (request_id, request.nonce, decision, channel, actor.strip(), instant),
                )
            except sqlite3.IntegrityError:
                return False, "already_decided"
            state = "approved" if decision == "approve" else "denied"
            updated = request.model_copy(update={"state": state})
            conn.execute(
                "UPDATE cancellation_requests SET state=?, body=? WHERE request_id=? "
                "AND state='pending_approval'",
                (state, updated.model_dump_json(), request_id),
            )
        return True, "approved" if decision == "approve" else "rejected"

    def transition_cancellation_request(
        self, request_id: str, expected: set[str], state: str, *,
        status_after: str | None = None, reason: str | None = None,
    ) -> bool:
        allowed = {"approved", "denied", "approval_expired", "superseded", "cancel_pending", "canceled", "filled", "unknown", "rejected", "expired"}
        if state not in allowed or not expected or not expected <= allowed | {"pending_approval"}:
            raise ValueError("cancellation request transition is invalid")
        placeholders = ",".join("?" for _ in expected)
        with self.connect() as conn:
            row = conn.execute(
                "SELECT state, body FROM cancellation_requests WHERE request_id=?", (request_id,),
            ).fetchone()
            if row is None or row["state"] not in expected:
                return False
            request = CancellationRequest.model_validate_json(row["body"]).model_copy(update={
                "state": state,
                "status_after": status_after,
                "reason": reason,
            })
            cursor = conn.execute(
                f"UPDATE cancellation_requests SET state=?, body=? WHERE request_id=? "
                f"AND state IN ({placeholders})",
                (state, request.model_dump_json(), request_id, *sorted(expected)),
            )
            return cursor.rowcount == 1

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
        """Count attempted sends, including temporally uncertain legacy sends.

        A valid explicit execution_date wins. Legacy bodies use their first
        authenticated submitted/unknown_result boundary, in ledger order, UTC.
        Missing, invalid or unauthenticated dates reserve capacity on every day;
        the analysis trade_date never supplies evidence of an actual send day.
        """
        placeholders = ",".join("?" * len(_SENT_STATES))
        with self.connect() as conn:
            intents = conn.execute(
                f"SELECT intent_id, client_order_id, body FROM intents WHERE state IN ({placeholders})",
                _SENT_STATES,
            ).fetchall()
            count = 0
            legacy = []
            for intent in intents:
                try:
                    body = json.loads(intent["body"])
                    explicit = body.get("execution_date")
                except (ValueError, AttributeError):
                    count += 1
                    continue
                if explicit is None:
                    legacy.append(intent)
                elif _valid_execution_date(explicit) is None or explicit == trade_date:
                    count += 1
            if not legacy:
                return count
            # State and authenticated evidence are read in the same transaction.
            rows = conn.execute("SELECT * FROM audit ORDER BY seq").fetchall()
            try:
                authenticated = verify_chain(rows)[0]
            except (TypeError, ValueError):
                authenticated = False
            if not authenticated:
                return count + len(legacy)
            boundaries = {}
            for row in rows:
                if row["type"] in ("submitted", "unknown_result"):
                    boundaries.setdefault(row["intent_id"], row)
            now = time.time()
            for intent in legacy:
                boundary = boundaries.get(intent["intent_id"])
                day = _legacy_execution_date(boundary, intent["client_order_id"], now)
                if day is None or day == trade_date:
                    count += 1
            return count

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
            if row is not None and row["expires_at"] > now:
                return False
            conn.execute(
                "INSERT INTO lease (id, holder, expires_at) VALUES (1, ?, ?) "
                "ON CONFLICT(id) DO UPDATE SET holder = excluded.holder, expires_at = excluded.expires_at",
                (holder, now + ttl_seconds),
            )
            return True

    def renew_lease(self, holder: str, ttl_seconds: float) -> bool:
        now = time.time()
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE lease SET expires_at = ? WHERE id = 1 AND holder = ? AND expires_at > ?",
                (now + ttl_seconds, holder, now),
            )
            return cur.rowcount == 1

    @contextmanager
    def run_lease(self, holder: str, ttl_seconds: float = 300):
        """Own a run using a unique token, renewing until the caller exits."""
        if ttl_seconds <= 0:
            raise ValueError("run lease TTL must be positive")
        owner = f"{holder}:{uuid.uuid4().hex}"
        if not self.acquire_lease(owner, ttl_seconds):
            yield False
            return
        stop = threading.Event()
        lost = threading.Event()

        def heartbeat():
            while not stop.wait(ttl_seconds / 3):
                try:
                    if not self.renew_lease(owner, ttl_seconds):
                        lost.set()
                        return
                except Exception:
                    lost.set()
                    return

        worker = threading.Thread(target=heartbeat, daemon=True)
        worker.start()
        try:
            yield True
            if lost.is_set():
                raise RuntimeError("execution run lease ownership lost")
        finally:
            stop.set()
            worker.join()
            self.release_lease(owner)

    @contextmanager
    def execution_lock(self, timeout: float | None = None):
        """Serialize gate/snapshot/send across processes without holding SQLite.

        OS locks release on process exit, including crashes. Canonical database
        paths ensure relative paths and symlinks share the same sidecar lock. A
        timeout bounds only this caller's wait; omitted timeout preserves the
        historical blocking behavior.
        """
        if timeout is not None and (isinstance(timeout, bool) or not isinstance(timeout, (int, float))
                                    or not math.isfinite(timeout) or timeout < 0):
            raise ValueError("execution lock timeout must be finite and non-negative")
        deadline = None if timeout is None else time.monotonic() + timeout

        def wait_or_timeout():
            if deadline is None:
                time.sleep(0.05)
                return
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise TimeoutError("execution lock busy")
            time.sleep(min(0.05, remaining))

        lock_path = Path(str(self.path.resolve()) + ".execution.lock")
        with lock_path.open("a+b") as handle:
            if os.name == "nt":
                import msvcrt
                handle.seek(0, os.SEEK_END)
                if handle.tell() == 0:
                    handle.write(b"\0")
                    handle.flush()
                while True:
                    handle.seek(0)
                    try:
                        msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
                        break
                    except OSError:
                        wait_or_timeout()
                try:
                    yield
                finally:
                    handle.seek(0)
                    msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                if deadline is None:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
                else:
                    while True:
                        try:
                            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                            break
                        except BlockingIOError:
                            wait_or_timeout()
                try:
                    yield
                finally:
                    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)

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

    # --- deterministic watch state ----------------------------------------

    @staticmethod
    def _watch_identity(account_key: str, mode: str) -> tuple[str, str]:
        if not isinstance(account_key, str) or not account_key.strip():
            raise ValueError("watch account key is required")
        if mode not in {"paper", "live"}:
            raise ValueError("watch mode must be paper or live")
        return account_key.strip(), mode

    @staticmethod
    def _watch_time(name: str, value: float, *, optional: bool = False) -> float | None:
        if value is None and optional:
            return None
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value < 0):
            raise ValueError(f"watch {name} must be finite and non-negative")
        return float(value)

    @staticmethod
    def _watch_session_date(session_date: str | None, *, required: bool = False) -> str | None:
        if session_date is None and not required:
            return None
        if _valid_execution_date(session_date) is None:
            raise ValueError("watch session date must be YYYY-MM-DD")
        return session_date

    def watch_state(self, account_key: str, mode: str) -> dict | None:
        account_key, mode = self._watch_identity(account_key, mode)
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM watch_state WHERE account_key=? AND mode=?",
                               (account_key, mode)).fetchone()
        return dict(row) if row is not None else None

    def record_watch_pass(self, account_key: str, mode: str, session_date: str, at: float,
                          last_data_age_seconds: float | None = None) -> None:
        account_key, mode = self._watch_identity(account_key, mode)
        session_date = self._watch_session_date(session_date, required=True)
        at = self._watch_time("pass time", at)
        age = self._watch_time("data age", last_data_age_seconds, optional=True)
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO watch_state (account_key, mode, last_pass_at, last_data_age_seconds, "
                "consecutive_failures, notified_failures, session_date, failure_reason) "
                "VALUES (?, ?, ?, ?, 0, 0, ?, NULL) ON CONFLICT(account_key, mode) DO UPDATE SET "
                "last_pass_at=excluded.last_pass_at, last_data_age_seconds=excluded.last_data_age_seconds, "
                "consecutive_failures=0, notified_failures=0, session_date=excluded.session_date, "
                "failure_reason=NULL",
                (account_key, mode, at, age, session_date),
            )

    def record_watch_failure(self, account_key: str, mode: str, at: float, reason: str) -> int:
        account_key, mode = self._watch_identity(account_key, mode)
        at = self._watch_time("failure time", at)
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("watch failure reason is required")
        with self.connect() as conn:
            conn.execute(
                "INSERT INTO watch_state (account_key, mode, last_pass_at, last_data_age_seconds, "
                "consecutive_failures, notified_failures, session_date, failure_reason) "
                "VALUES (?, ?, ?, NULL, 1, 0, NULL, ?) ON CONFLICT(account_key, mode) DO UPDATE SET "
                "last_pass_at=excluded.last_pass_at, last_data_age_seconds=NULL, "
                "consecutive_failures=watch_state.consecutive_failures+1, failure_reason=excluded.failure_reason",
                (account_key, mode, at, reason.strip()),
            )
            row = conn.execute("SELECT consecutive_failures FROM watch_state WHERE account_key=? AND mode=?",
                               (account_key, mode)).fetchone()
        return int(row["consecutive_failures"])

    def mark_watch_failures_notified(self, account_key: str, mode: str, count: int) -> bool:
        account_key, mode = self._watch_identity(account_key, mode)
        if type(count) is not int or count < 1:
            raise ValueError("watch notification count must be a positive integer")
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE watch_state SET notified_failures=? WHERE account_key=? AND mode=? "
                "AND consecutive_failures>=? AND notified_failures<?",
                (count, account_key, mode, count, count),
            )
        return cur.rowcount == 1

    def reset_watch_failures_notified(self, account_key: str, mode: str, count: int) -> bool:
        """Allow a failed notification to be retried at the same threshold."""
        account_key, mode = self._watch_identity(account_key, mode)
        if type(count) is not int or count < 1:
            raise ValueError("watch notification count must be a positive integer")
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE watch_state SET notified_failures=0 WHERE account_key=? AND mode=? "
                "AND consecutive_failures>=? AND notified_failures=?",
                (account_key, mode, count, count),
            )
        return cur.rowcount == 1

    def set_watch_condition(self, account_key: str, mode: str, condition_key: str, active: bool,
                            observed_at: float, session_date: str | None = None,
                            threshold: float | None = None, value: float | None = None,
                            reason: str = "") -> bool:
        account_key, mode = self._watch_identity(account_key, mode)
        if (not isinstance(condition_key, str) or not condition_key.startswith(("ticker_loss:", "market:"))
                or len(condition_key) > 128):
            raise ValueError("invalid watch condition key")
        if type(active) is not bool:
            raise ValueError("watch condition active must be a boolean")
        if condition_key.startswith("ticker_loss:"):
            ticker = condition_key.partition(":")[2]
            if not ticker or ticker != ticker.strip().upper():
                raise ValueError("ticker watch condition must use a canonical symbol")
            session_date = self._watch_session_date(session_date, required=True)
        else:
            session_date = self._watch_session_date(session_date)
        observed_at = self._watch_time("observation time", observed_at)
        threshold = self._watch_time("threshold", threshold, optional=True)
        if value is not None and (isinstance(value, bool) or not isinstance(value, (int, float))
                                  or not math.isfinite(value)):
            raise ValueError("watch observed value must be finite")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("watch condition reason is required")
        with self.connect() as conn:
            row = conn.execute(
                "SELECT active, activated_at, session_date FROM watch_conditions WHERE account_key=? AND mode=? "
                "AND condition_key=?", (account_key, mode, condition_key),
            ).fetchone()
            same_scope = (row is not None and
                          (not condition_key.startswith("ticker_loss:") or row["session_date"] == session_date))
            previously_active = bool(row["active"]) if same_scope else False
            changed = previously_active != active
            activated_at = row["activated_at"] if same_scope else None
            if active and not previously_active:
                activated_at = observed_at
            conn.execute(
                "INSERT INTO watch_conditions (account_key, mode, condition_key, active, session_date, "
                "activated_at, observed_at, threshold, observed_value, reason) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(account_key, mode, condition_key) DO UPDATE SET active=excluded.active, "
                "session_date=excluded.session_date, activated_at=excluded.activated_at, "
                "observed_at=excluded.observed_at, threshold=excluded.threshold, "
                "observed_value=excluded.observed_value, reason=excluded.reason",
                (account_key, mode, condition_key, int(active), session_date, activated_at,
                 observed_at, threshold, value, reason.strip()),
            )
        return changed

    def watch_condition(self, account_key: str, mode: str, condition_key: str) -> dict | None:
        account_key, mode = self._watch_identity(account_key, mode)
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM watch_conditions WHERE account_key=? AND mode=? AND condition_key=?",
                (account_key, mode, condition_key),
            ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["active"] = bool(result["active"])
        return result

    def active_watch_conditions(self, account_key: str, mode: str, session_date: str,
                                ticker: str | None = None) -> list[dict]:
        account_key, mode = self._watch_identity(account_key, mode)
        session_date = self._watch_session_date(session_date, required=True)
        if ticker is not None:
            if not isinstance(ticker, str) or not ticker.strip():
                raise ValueError("watch ticker is required")
            ticker = ticker.strip().upper()
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM watch_conditions WHERE account_key=? AND mode=? AND active=1",
                (account_key, mode),
            ).fetchall()
        result = []
        for row in rows:
            key = row["condition_key"]
            if key.startswith("market:") or (key.startswith("ticker_loss:")
                                               and row["session_date"] == session_date
                                               and (ticker is None or key.partition(":")[2] == ticker)):
                item = dict(row)
                item["active"] = True
                result.append(item)
        return result

    def reserve_watch_action(self, account_key: str, mode: str, session_date: str, ticker: str,
                             action_type: str, action_id: str, details: dict) -> bool:
        account_key, mode = self._watch_identity(account_key, mode)
        session_date = self._watch_session_date(session_date, required=True)
        if not isinstance(ticker, str) or not ticker.strip():
            raise ValueError("watch action ticker is required")
        ticker = ticker.strip().upper()
        if action_type not in {"notify", "block", "close"}:
            raise ValueError("unsupported watch action type")
        if not isinstance(action_id, str) or not action_id.strip():
            raise ValueError("watch action identity is required")
        if not isinstance(details, dict):
            raise ValueError("watch action details must be an object")
        body = json.dumps(details, sort_keys=True, allow_nan=False)
        with self.connect() as conn:
            try:
                cur = conn.execute(
                    "INSERT INTO watch_actions (action_id, account_key, mode, session_date, ticker, "
                    "action_type, status, intent_id, body) VALUES (?, ?, ?, ?, ?, ?, 'reserved', NULL, ?)",
                    (action_id.strip(), account_key, mode, session_date, ticker, action_type, body),
                )
            except sqlite3.IntegrityError:
                return False
        return cur.rowcount == 1

    def watch_action(self, action_id: str) -> dict | None:
        if not isinstance(action_id, str) or not action_id.strip():
            raise ValueError("watch action identity is required")
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM watch_actions WHERE action_id=?",
                               (action_id.strip(),)).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["body"] = json.loads(result["body"])
        return result

    def watch_action_for(self, account_key: str, mode: str, session_date: str, ticker: str,
                         action_type: str) -> dict | None:
        """Recover a reserved action after restart using its natural identity."""
        account_key, mode = self._watch_identity(account_key, mode)
        session_date = self._watch_session_date(session_date, required=True)
        if not isinstance(ticker, str) or not ticker.strip():
            raise ValueError("watch action ticker is required")
        ticker = ticker.strip().upper()
        if action_type not in {"notify", "block", "close"}:
            raise ValueError("unsupported watch action type")
        with self.connect() as conn:
            row = conn.execute(
                "SELECT * FROM watch_actions WHERE account_key=? AND mode=? AND session_date=? "
                "AND ticker=? AND action_type=?",
                (account_key, mode, session_date, ticker, action_type),
            ).fetchone()
        if row is None:
            return None
        result = dict(row)
        result["body"] = json.loads(result["body"])
        return result

    def pending_watch_notifications(self, account_key: str, mode: str,
                                    session_date: str) -> list[dict]:
        account_key, mode = self._watch_identity(account_key, mode)
        session_date = self._watch_session_date(session_date, required=True)
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM watch_actions WHERE account_key=? AND mode=? AND session_date<=? AND ("
                "(action_type IN ('notify', 'block') AND status IN "
                "('reserved', 'notification_failed', 'notification_sending')) "
                "OR (action_type='close' AND status='pending_approval')) "
                "ORDER BY rowid",
                (account_key, mode, session_date),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["body"] = json.loads(item["body"])
            notification_status = item["body"].get("notification_status")
            if notification_status is None:
                notification_status = ("reserved" if item["status"] == "reserved"
                                       else "notification_failed")
            if notification_status not in {"reserved", "notification_failed", "sending"}:
                continue
            result.append(item)
        return result

    def claim_watch_notification(self, action_id: str, now: float,
                                 recovery_after_seconds: float = 60.0) -> dict | None:
        """Atomically claim a durable watch alert before invoking its external notifier.

        A stale ``sending`` claim can be recovered after a process crash. Live close
        approval notices are suppressed once the underlying intent leaves the
        pending-approval state.
        """
        if not isinstance(action_id, str) or not action_id.strip():
            raise ValueError("watch action identity is required")
        if (isinstance(now, bool) or not isinstance(now, (int, float))
                or not math.isfinite(now) or now < 0):
            raise ValueError("watch notification time must be a finite non-negative number")
        if (isinstance(recovery_after_seconds, bool)
                or not isinstance(recovery_after_seconds, (int, float))
                or not math.isfinite(recovery_after_seconds) or recovery_after_seconds <= 0):
            raise ValueError("watch notification recovery interval must be positive and finite")

        with self.connect() as conn:
            row = conn.execute("SELECT * FROM watch_actions WHERE action_id=?",
                               (action_id.strip(),)).fetchone()
            if row is None:
                return None
            action = dict(row)
            body = json.loads(action["body"])
            top_status = action["status"]
            notification_status = body.get("notification_status")
            if notification_status is None:
                notification_status = ("reserved" if top_status == "reserved"
                                       else "notification_failed")

            if action["action_type"] == "close":
                if top_status != "pending_approval":
                    return None
                intent = conn.execute("SELECT state FROM intents WHERE intent_id=?",
                                      (action["intent_id"],)).fetchone()
                if intent is None or intent["state"] != "pending_approval":
                    if notification_status in {"reserved", "notification_failed", "sending"}:
                        body.update({"notification_status": "superseded",
                                     "notification_superseded_at": now})
                        encoded = json.dumps(body, sort_keys=True, allow_nan=False)
                        conn.execute(
                            "UPDATE watch_actions SET body=? WHERE action_id=? AND status=? AND body=?",
                            (encoded, action["action_id"], top_status, action["body"]),
                        )
                    return None
            elif action["action_type"] not in {"notify", "block"}:
                return None

            if notification_status == "sending":
                started_at = body.get("notification_started_at")
                if (isinstance(started_at, bool) or not isinstance(started_at, (int, float))
                        or not math.isfinite(started_at)
                        or started_at > now - recovery_after_seconds):
                    return None
            elif notification_status not in {"reserved", "notification_failed"}:
                return None

            claim_id = uuid.uuid4().hex
            body.update({"notification_status": "sending",
                         "notification_started_at": now,
                         "notification_claim_id": claim_id})
            encoded = json.dumps(body, sort_keys=True, allow_nan=False)
            new_status = ("notification_sending" if action["action_type"] in {"notify", "block"}
                          else top_status)
            cur = conn.execute(
                "UPDATE watch_actions SET status=?, body=? WHERE action_id=? AND status=? AND body=?",
                (new_status, encoded, action["action_id"], top_status, action["body"]),
            )
            if cur.rowcount != 1:
                return None
            action["status"] = new_status
            action["body"] = body
            return action

    def renew_watch_notification(self, action_id: str, claim_id: str, now: float) -> bool:
        """Extend a live sender's claim so slow external delivery is not duplicated."""
        if not isinstance(action_id, str) or not action_id.strip():
            raise ValueError("watch action identity is required")
        if not isinstance(claim_id, str) or not claim_id.strip():
            raise ValueError("watch notification claim identity is required")
        if (isinstance(now, bool) or not isinstance(now, (int, float))
                or not math.isfinite(now) or now < 0):
            raise ValueError("watch notification time must be a finite non-negative number")
        with self.connect() as conn:
            row = conn.execute("SELECT status, body FROM watch_actions WHERE action_id=?",
                               (action_id.strip(),)).fetchone()
            if row is None:
                return False
            body = json.loads(row["body"])
            if (body.get("notification_status") != "sending"
                    or body.get("notification_claim_id") != claim_id):
                return False
            started_at = body.get("notification_started_at")
            if (isinstance(started_at, bool) or not isinstance(started_at, (int, float))
                    or not math.isfinite(started_at) or now < started_at):
                return False
            body["notification_started_at"] = now
            encoded = json.dumps(body, sort_keys=True, allow_nan=False)
            cur = conn.execute(
                "UPDATE watch_actions SET body=? WHERE action_id=? AND status=? AND body=?",
                (encoded, action_id.strip(), row["status"], row["body"]),
            )
            return cur.rowcount == 1

    def finish_watch_notification(self, action_id: str, claim_id: str,
                                  delivered: bool | None, now: float) -> bool:
        """Finish a claimed watch alert; ``None`` supersedes a stale close notice."""
        if not isinstance(action_id, str) or not action_id.strip():
            raise ValueError("watch action identity is required")
        if not isinstance(claim_id, str) or not claim_id.strip():
            raise ValueError("watch notification claim identity is required")
        if delivered is not None and not isinstance(delivered, bool):
            raise ValueError("watch notification outcome must be boolean or None")
        if (isinstance(now, bool) or not isinstance(now, (int, float))
                or not math.isfinite(now) or now < 0):
            raise ValueError("watch notification time must be a finite non-negative number")
        with self.connect() as conn:
            row = conn.execute("SELECT status, action_type, body FROM watch_actions WHERE action_id=?",
                               (action_id.strip(),)).fetchone()
            if row is None:
                return False
            body = json.loads(row["body"])
            if (body.get("notification_status") != "sending"
                    or body.get("notification_claim_id") != claim_id):
                return False
            if row["action_type"] == "close":
                if row["status"] != "pending_approval":
                    return False
                status = ("superseded" if delivered is None else
                          "notified" if delivered else "notification_failed")
                if delivered is None:
                    body["notification_superseded_at"] = now
                else:
                    body["last_notification_at"] = now
            elif row["action_type"] in {"notify", "block"}:
                if delivered is None or row["status"] != "notification_sending":
                    return False
                status = "notified" if delivered else "notification_failed"
                body["last_notification_at"] = now
            else:
                return False
            body["notification_status"] = status
            body.pop("notification_started_at", None)
            body.pop("notification_claim_id", None)
            encoded = json.dumps(body, sort_keys=True, allow_nan=False)
            new_status = (row["status"] if row["action_type"] == "close" else status)
            cur = conn.execute(
                "UPDATE watch_actions SET status=?, body=? WHERE action_id=? AND status=? AND body=?",
                (new_status, encoded, action_id.strip(), row["status"], row["body"]),
            )
            return cur.rowcount == 1

    def pending_watch_closes(self, account_key: str, mode: str,
                             session_date: str) -> list[dict]:
        account_key, mode = self._watch_identity(account_key, mode)
        session_date = self._watch_session_date(session_date, required=True)
        with self.connect() as conn:
            rows = conn.execute(
                "SELECT * FROM watch_actions WHERE account_key=? AND mode=? AND session_date=? "
                "AND action_type='close' AND status='reserved' ORDER BY rowid",
                (account_key, mode, session_date),
            ).fetchall()
        result = []
        for row in rows:
            item = dict(row)
            item["body"] = json.loads(item["body"])
            result.append(item)
        return result

    def update_watch_action(self, action_id: str, expected_status: str, status: str,
                            intent_id: str | None = None, details: dict | None = None) -> bool:
        if not isinstance(action_id, str) or not action_id.strip():
            raise ValueError("watch action identity is required")
        if not isinstance(expected_status, str) or not expected_status.strip() \
                or not isinstance(status, str) or not status.strip():
            raise ValueError("watch action statuses are required")
        if intent_id is not None and (not isinstance(intent_id, str) or not intent_id.strip()):
            raise ValueError("watch action intent identity is invalid")
        if details is not None and not isinstance(details, dict):
            raise ValueError("watch action details must be an object")
        with self.connect() as conn:
            row = conn.execute("SELECT body FROM watch_actions WHERE action_id=? AND status=?",
                               (action_id.strip(), expected_status)).fetchone()
            if row is None:
                return False
            body = json.loads(row["body"])
            if details is not None:
                body.update(details)
            encoded = json.dumps(body, sort_keys=True, allow_nan=False)
            cur = conn.execute(
                "UPDATE watch_actions SET status=?, intent_id=COALESCE(?, intent_id), body=? "
                "WHERE action_id=? AND status=?",
                (status.strip(), intent_id.strip() if intent_id else None, encoded,
                 action_id.strip(), expected_status),
            )
        return cur.rowcount == 1

    # --- event-triggered reanalysis queue ---------------------------------

    @staticmethod
    def _event_time(name: str, value: float) -> float:
        if (isinstance(value, bool) or not isinstance(value, (int, float))
                or not math.isfinite(value) or value < 0):
            raise ValueError(f"event {name} must be finite and non-negative")
        return float(value)

    @staticmethod
    def _reanalysis_job_row(row, trigger_ids: list[str] | None = None) -> dict | None:
        if row is None:
            return None
        result = dict(row)
        result["trigger_ids"] = trigger_ids or []
        return result

    def enqueue_event_trigger(self, *, account_key: str, mode: str, ticker: str,
                              kind: str, source_id: str, event_at: float,
                              observed_at: float, observed_session_date: str,
                              details: dict,
                              cooldown_seconds: float | None = None) -> dict:
        """Persist one deterministic event and merge it into a ticker job."""
        account_key, mode = self._watch_identity(account_key, mode)
        if not isinstance(ticker, str) or not ticker.strip():
            raise ValueError("event ticker is required")
        ticker = ticker.strip().upper()
        if kind not in {"sec_8k", "gap"}:
            raise ValueError("event kind must be sec_8k or gap")
        if not isinstance(source_id, str) or not source_id.strip():
            raise ValueError("event source identity is required")
        source_id = source_id.strip()
        event_at = self._event_time("event_at", event_at)
        observed_at = self._event_time("observed_at", observed_at)
        observed_session_date = self._watch_session_date(
            observed_session_date, required=True
        )
        if not isinstance(details, dict):
            raise ValueError("event details must be an object")
        if cooldown_seconds is not None and (
                isinstance(cooldown_seconds, bool)
                or not isinstance(cooldown_seconds, (int, float))
                or not math.isfinite(cooldown_seconds) or cooldown_seconds <= 0):
            raise ValueError("event cooldown must be finite and positive")
        details_json = json.dumps(details, sort_keys=True, allow_nan=False)
        trigger_id = hashlib.sha256(
            f"{account_key}\0{mode}\0{kind}\0{source_id}".encode()
        ).hexdigest()

        with self.connect() as conn:
            existing = conn.execute(
                "SELECT trigger_id, job_id, outcome FROM event_triggers "
                "WHERE account_key=? AND mode=? AND kind=? AND source_id=?",
                (account_key, mode, kind, source_id),
            ).fetchone()
            if existing is not None:
                return {"created": False, "outcome": "duplicate",
                        "trigger_id": existing["trigger_id"], "job_id": existing["job_id"]}

            active = conn.execute(
                "SELECT job_id, state FROM reanalysis_jobs WHERE account_key=? AND mode=? "
                "AND ticker=? AND state IN ('queued', 'running') ORDER BY enqueued_at LIMIT 1",
                (account_key, mode, ticker),
            ).fetchone()
            if active is not None:
                job_id = active["job_id"]
                outcome = "merged"
                reason = None
            else:
                latest_start = conn.execute(
                    "SELECT MAX(started_at) AS started_at FROM reanalysis_jobs "
                    "WHERE account_key=? AND mode=? AND ticker=?",
                    (account_key, mode, ticker),
                ).fetchone()["started_at"]
                if (cooldown_seconds is not None and latest_start is not None
                        and observed_at - float(latest_start) < cooldown_seconds):
                    job_id = None
                    outcome = "cooldown"
                    reason = "ticker_cooldown"
                else:
                    job_id = hashlib.sha256(
                        f"reanalysis\0{account_key}\0{mode}\0{ticker}\0{trigger_id}".encode()
                    ).hexdigest()
                    outcome = "queued"
                    reason = None
                    conn.execute(
                        "INSERT INTO reanalysis_jobs(job_id, account_key, mode, ticker, state, enqueued_at) "
                        "VALUES (?, ?, ?, ?, 'queued', ?)",
                        (job_id, account_key, mode, ticker, observed_at),
                    )
            conn.execute(
                "INSERT INTO event_triggers(trigger_id, account_key, mode, ticker, kind, source_id, "
                "event_at, observed_at, observed_session_date, outcome, reason, details_json, job_id) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (trigger_id, account_key, mode, ticker, kind, source_id, event_at, observed_at,
                 observed_session_date, outcome, reason, details_json, job_id),
            )
        return {"created": True, "outcome": outcome, "reason": reason,
                "trigger_id": trigger_id, "job_id": job_id}

    def record_event_trigger_outcome(self, *, account_key: str, mode: str, ticker: str,
                                     kind: str, source_id: str, event_at: float,
                                     observed_at: float, observed_session_date: str,
                                     outcome: str, reason: str, details: dict) -> dict:
        """Persist a deduplicated source that was deliberately not queued."""
        account_key, mode = self._watch_identity(account_key, mode)
        if not isinstance(ticker, str) or not ticker.strip():
            raise ValueError("event ticker is required")
        ticker = ticker.strip().upper()
        if kind not in {"sec_8k", "gap"}:
            raise ValueError("event kind must be sec_8k or gap")
        if outcome not in {"cooldown", "budget", "ignored"}:
            raise ValueError("event outcome is invalid")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("event outcome reason is required")
        if not isinstance(source_id, str) or not source_id.strip():
            raise ValueError("event source identity is required")
        source_id = source_id.strip()
        event_at = self._event_time("event_at", event_at)
        observed_at = self._event_time("observed_at", observed_at)
        observed_session_date = self._watch_session_date(
            observed_session_date, required=True
        )
        if not isinstance(details, dict):
            raise ValueError("event details must be an object")
        details_json = json.dumps(details, sort_keys=True, allow_nan=False)
        trigger_id = hashlib.sha256(
            f"{account_key}\0{mode}\0{kind}\0{source_id}".encode()
        ).hexdigest()
        with self.connect() as conn:
            existing = conn.execute(
                "SELECT trigger_id, outcome FROM event_triggers "
                "WHERE account_key=? AND mode=? AND kind=? AND source_id=?",
                (account_key, mode, kind, source_id),
            ).fetchone()
            if existing is not None:
                return {"created": False, "outcome": "duplicate",
                        "trigger_id": existing["trigger_id"], "job_id": None}
            conn.execute(
                "INSERT INTO event_triggers(trigger_id, account_key, mode, ticker, kind, source_id, "
                "event_at, observed_at, observed_session_date, outcome, reason, details_json) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (trigger_id, account_key, mode, ticker, kind, source_id, event_at, observed_at,
                 observed_session_date, outcome, reason.strip(), details_json),
            )
        return {"created": True, "outcome": outcome,
                "trigger_id": trigger_id, "job_id": None}

    def latest_queued_event_at(self, account_key: str, mode: str, ticker: str) -> float | None:
        account_key, mode = self._watch_identity(account_key, mode)
        if not isinstance(ticker, str) or not ticker.strip():
            raise ValueError("event ticker is required")
        with self.connect() as conn:
            row = conn.execute(
                "SELECT MAX(observed_at) AS observed_at FROM event_triggers "
                "WHERE account_key=? AND mode=? AND ticker=? AND outcome IN ('queued', 'merged')",
                (account_key, mode, ticker.strip().upper()),
            ).fetchone()
        return row["observed_at"] if row is not None else None

    def get_reanalysis_job(self, job_id: str) -> dict | None:
        if not isinstance(job_id, str) or not job_id.strip():
            raise ValueError("reanalysis job identity is required")
        with self.connect() as conn:
            row = conn.execute("SELECT * FROM reanalysis_jobs WHERE job_id=?",
                               (job_id.strip(),)).fetchone()
            if row is None:
                return None
            trigger_ids = [item["trigger_id"] for item in conn.execute(
                "SELECT trigger_id FROM event_triggers WHERE job_id=? "
                "ORDER BY observed_at, rowid", (job_id.strip(),)
            ).fetchall()]
        return self._reanalysis_job_row(row, trigger_ids)

    def claim_reanalysis(self, account_key: str, mode: str, *, now: float,
                         lease_seconds: float, execution_session_date: str,
                         trade_date: str) -> dict | None:
        """Atomically claim the oldest queued job, recovering expired workers."""
        account_key, mode = self._watch_identity(account_key, mode)
        now = self._event_time("claim time", now)
        if (isinstance(lease_seconds, bool) or not isinstance(lease_seconds, (int, float))
                or not math.isfinite(lease_seconds) or lease_seconds <= 0):
            raise ValueError("reanalysis lease must be finite and positive")
        execution_session_date = self._watch_session_date(
            execution_session_date, required=True
        )
        trade_date = self._watch_session_date(trade_date, required=True)
        with self.connect() as conn:
            conn.execute(
                "UPDATE reanalysis_jobs SET state='queued', claim_id=NULL, claim_until=NULL "
                "WHERE account_key=? AND mode=? AND state='running' AND claim_until<=?",
                (account_key, mode, now),
            )
            row = conn.execute(
                "SELECT * FROM reanalysis_jobs WHERE account_key=? AND mode=? AND state='queued' "
                "AND (not_before IS NULL OR not_before<=?) "
                "ORDER BY enqueued_at, rowid LIMIT 1", (account_key, mode, now)
            ).fetchone()
            if row is None:
                return None
            claim_id = uuid.uuid4().hex
            cur = conn.execute(
                "UPDATE reanalysis_jobs SET state='running', claim_id=?, claim_until=?, "
                "execution_session_date=?, trade_date=?, "
                "not_before=NULL "
                "WHERE job_id=? AND state='queued'",
                (claim_id, now + float(lease_seconds), execution_session_date,
                 trade_date, row["job_id"]),
            )
            if cur.rowcount != 1:
                return None
            claimed = conn.execute("SELECT * FROM reanalysis_jobs WHERE job_id=?",
                                   (row["job_id"],)).fetchone()
            trigger_ids = [item["trigger_id"] for item in conn.execute(
                "SELECT trigger_id FROM event_triggers WHERE job_id=? "
                "ORDER BY observed_at, rowid", (row["job_id"],)
            ).fetchall()]
        result = self._reanalysis_job_row(claimed, trigger_ids)
        result["claim_id"] = claim_id
        return result

    def mark_reanalysis_started(self, job_id: str, claim_id: str, *, at: float) -> bool:
        """Record the analysis-attempt time used by the per-ticker cooldown."""
        if not isinstance(job_id, str) or not job_id.strip() \
                or not isinstance(claim_id, str) or not claim_id.strip():
            raise ValueError("reanalysis claim identity is required")
        at = self._event_time("reanalysis start time", at)
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE reanalysis_jobs SET started_at=? WHERE job_id=? AND state='running' "
                "AND claim_id=? AND claim_until>?",
                (at, job_id.strip(), claim_id.strip(), at),
            )
        return cur.rowcount == 1

    def renew_reanalysis_claim(self, job_id: str, claim_id: str, *, now: float,
                               lease_seconds: float) -> bool:
        now = self._event_time("claim renewal time", now)
        if (isinstance(lease_seconds, bool) or not isinstance(lease_seconds, (int, float))
                or not math.isfinite(lease_seconds) or lease_seconds <= 0):
            raise ValueError("reanalysis lease must be finite and positive")
        if not isinstance(job_id, str) or not job_id.strip() \
                or not isinstance(claim_id, str) or not claim_id.strip():
            raise ValueError("reanalysis claim identity is required")
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE reanalysis_jobs SET claim_until=? WHERE job_id=? AND state='running' "
                "AND claim_id=? AND claim_until>?",
                (now + float(lease_seconds), job_id.strip(), claim_id.strip(), now),
            )
        return cur.rowcount == 1

    def defer_reanalysis(self, job_id: str, claim_id: str, *, reason: str,
                         not_before: float) -> bool:
        if not isinstance(job_id, str) or not job_id.strip() \
                or not isinstance(claim_id, str) or not claim_id.strip():
            raise ValueError("reanalysis claim identity is required")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("reanalysis defer reason is required")
        not_before = self._event_time("reanalysis retry time", not_before)
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE reanalysis_jobs SET state='queued', claim_id=NULL, claim_until=NULL, "
                "not_before=?, reason=? WHERE job_id=? AND state='running' AND claim_id=?",
                (not_before, reason.strip(), job_id.strip(), claim_id.strip()),
            )
        return cur.rowcount == 1

    def complete_reanalysis(self, job_id: str, claim_id: str, *, result: str,
                             at: float, intent_id: str | None,
                             reason: str | None = None) -> bool:
        if not isinstance(job_id, str) or not job_id.strip():
            raise ValueError("reanalysis job identity is required")
        if not isinstance(claim_id, str) or not claim_id.strip():
            raise ValueError("reanalysis claim identity is required")
        if result not in {"completed", "skipped", "failed"}:
            raise ValueError("reanalysis result must be completed, skipped, or failed")
        at = self._event_time("completion time", at)
        if intent_id is not None and (not isinstance(intent_id, str) or not intent_id.strip()):
            raise ValueError("reanalysis intent identity is invalid")
        if reason is not None and (not isinstance(reason, str) or not reason.strip()):
            raise ValueError("reanalysis completion reason is invalid")
        with self.connect() as conn:
            cur = conn.execute(
                "UPDATE reanalysis_jobs SET state=?, result=?, reason=?, completed_at=?, "
                "claim_id=NULL, claim_until=NULL, intent_id=? "
                "WHERE job_id=? AND state='running' AND claim_id=?",
                (result, result, reason.strip() if reason else None, at,
                 intent_id.strip() if intent_id else None,
                 job_id.strip(), claim_id.strip()),
            )
        return cur.rowcount == 1

    def reserve_event_budget_notice(self, account_key: str, mode: str,
                                   session_date: str, *, at: float) -> bool:
        account_key, mode = self._watch_identity(account_key, mode)
        session_date = self._watch_session_date(session_date, required=True)
        at = self._event_time("budget notice time", at)
        with self.connect() as conn:
            cur = conn.execute(
                "INSERT OR IGNORE INTO event_budget_notices(account_key, mode, session_date, at) "
                "VALUES (?, ?, ?, ?)", (account_key, mode, session_date, at)
            )
        return cur.rowcount == 1

    def arm_event_reanalysis(self, account_key: str, mode: str, *, armed_at: float) -> tuple[float, bool]:
        """Persist the first-pass watermark and its audit record atomically."""
        account_key, mode = self._watch_identity(account_key, mode)
        armed_at = self._event_time("event reanalysis baseline", armed_at)
        with self.connect() as conn:
            row = conn.execute(
                "SELECT armed_at FROM event_reanalysis_state WHERE account_key=? AND mode=?",
                (account_key, mode),
            ).fetchone()
            if row is not None:
                return float(row["armed_at"]), False
            conn.execute(
                "INSERT INTO event_reanalysis_state(account_key, mode, armed_at) VALUES (?, ?, ?)",
                (account_key, mode, armed_at),
            )
            payload_json = json.dumps({
                "account_key": account_key, "mode": mode, "armed_at": armed_at,
            }, sort_keys=True, default=str)
            latest = conn.execute("SELECT hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
            prev_hash = latest["hash"] if latest else _GENESIS
            audit_at = time.time()
            conn.execute(
                "INSERT INTO audit(at, type, intent_id, payload_json, prev_hash, hash) "
                "VALUES (?, 'event_reanalysis_armed', NULL, ?, ?, ?)",
                (audit_at, payload_json, prev_hash,
                 _digest(prev_hash, audit_at, "event_reanalysis_armed", None, payload_json)),
            )
        return armed_at, True
