"""Independent, transactional store for supervisor task and usage accounting."""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import sqlite3
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import ROUND_CEILING, Decimal
from pathlib import Path

from tradingagents.supervisor.budget import BudgetPolicy, UsageReport
from tradingagents.supervisor.models import MemoryContextEntry
from tradingagents.supervisor.schedule import (
    IncidentTransition,
    ScheduledTask,
    TaskClaim,
    next_daily_occurrence,
)

_TASK_ID = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_SOURCE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,79}$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_ACCOUNT_REF = re.compile(r"^[0-9a-f]{16}$")
_INCIDENT_SUBJECT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,95}$")
_INCIDENT_STATE = re.compile(r"^[a-z][a-z0-9_-]{0,31}$")
_INCIDENT_SOURCES = {"watch", "risk", "budget", "audit", "project"}
_EVENT_REF = re.compile(r"^[0-9a-f]{32}$")


class BudgetAdmissionError(ValueError):
    """A supervisor task cannot be admitted under the configured budget."""


@dataclass(frozen=True)
class BudgetReservation:
    run_id: str
    task_id: str
    utc_day: str
    reserved_calls: int
    reserved_cost_usd: Decimal


def _cost_micros(value: Decimal | float | int) -> int:
    amount = Decimal(str(value)) * Decimal(1_000_000)
    if not amount.is_finite() or amount < 0:
        raise ValueError("cost must be finite and non-negative")
    return int(amount.to_integral_value(rounding=ROUND_CEILING))


def _as_utc(value: datetime | None) -> datetime:
    result = value or datetime.now(timezone.utc)
    if result.tzinfo is None:
        raise ValueError("timestamp must include a timezone")
    return result.astimezone(timezone.utc)


def _money(micros: int) -> Decimal:
    return Decimal(micros) / Decimal(1_000_000)


class SupervisorStore:
    """Private SQLite ledger; deliberately independent from TAI ExecutionStore."""

    def __init__(self, path: str | Path):
        self.path = Path(path).expanduser()
        self.path.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
        connection = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        try:
            connection.execute("PRAGMA journal_mode=WAL")
            connection.executescript(
                """
                CREATE TABLE IF NOT EXISTS budget_days (
                    utc_day TEXT PRIMARY KEY,
                    policy_json TEXT NOT NULL,
                    calls_reserved INTEGER NOT NULL DEFAULT 0,
                    calls_spent INTEGER NOT NULL DEFAULT 0,
                    cost_reserved_micros INTEGER NOT NULL DEFAULT 0,
                    cost_spent_micros INTEGER NOT NULL DEFAULT 0,
                    accounting_unknown INTEGER NOT NULL DEFAULT 0
                );
                CREATE TABLE IF NOT EXISTS supervisor_runs (
                    run_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL,
                    utc_day TEXT NOT NULL,
                    status TEXT NOT NULL,
                    reserved_calls INTEGER NOT NULL,
                    reserved_cost_micros INTEGER NOT NULL,
                    actual_calls INTEGER,
                    actual_cost_micros INTEGER,
                    duration_seconds REAL,
                    usage_status TEXT NOT NULL,
                    tokens_json TEXT,
                    reconciliation_ref TEXT,
                    created_at REAL NOT NULL,
                    started_at REAL,
                    finished_at REAL
                );
                CREATE INDEX IF NOT EXISTS supervisor_runs_by_day
                    ON supervisor_runs(utc_day, status);
                CREATE TABLE IF NOT EXISTS supervisor_tasks (
                    task_id TEXT PRIMARY KEY,
                    local_time TEXT NOT NULL,
                    timezone TEXT NOT NULL,
                    enabled INTEGER NOT NULL,
                    max_attempts INTEGER NOT NULL,
                    max_duration_seconds INTEGER NOT NULL,
                    misfire_grace_seconds INTEGER NOT NULL,
                    destination_ref TEXT,
                    next_due_at REAL NOT NULL,
                    last_status TEXT NOT NULL DEFAULT 'ready'
                );
                CREATE TABLE IF NOT EXISTS task_occurrences (
                    occurrence_id TEXT PRIMARY KEY,
                    task_id TEXT NOT NULL REFERENCES supervisor_tasks(task_id),
                    scheduled_for REAL NOT NULL,
                    status TEXT NOT NULL,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    retry_at REAL,
                    lease_until REAL,
                    current_attempt_id TEXT,
                    created_at REAL NOT NULL,
                    finished_at REAL,
                    UNIQUE(task_id, scheduled_for)
                );
                CREATE INDEX IF NOT EXISTS task_occurrences_by_task
                    ON task_occurrences(task_id, status, retry_at);
                CREATE TABLE IF NOT EXISTS task_attempts (
                    attempt_id TEXT PRIMARY KEY,
                    occurrence_id TEXT NOT NULL REFERENCES task_occurrences(occurrence_id),
                    attempt_no INTEGER NOT NULL,
                    status TEXT NOT NULL,
                    started_at REAL NOT NULL,
                    finished_at REAL,
                    result_digest TEXT,
                    UNIQUE(occurrence_id, attempt_no)
                );
                CREATE TABLE IF NOT EXISTS supervisor_incidents (
                    incident_ref TEXT PRIMARY KEY,
                    version INTEGER NOT NULL,
                    state_digest TEXT NOT NULL,
                    first_seen_at REAL NOT NULL,
                    last_seen_at REAL NOT NULL
                );
                CREATE TABLE IF NOT EXISTS supervisor_incident_events (
                    event_ref TEXT PRIMARY KEY,
                    incident_ref TEXT NOT NULL REFERENCES supervisor_incidents(incident_ref),
                    version INTEGER NOT NULL,
                    state_digest TEXT NOT NULL,
                    created_at REAL NOT NULL,
                    UNIQUE(incident_ref, version)
                );
                CREATE TABLE IF NOT EXISTS supervisor_deliveries (
                    event_ref TEXT NOT NULL,
                    destination_ref TEXT NOT NULL,
                    content_digest TEXT,
                    status TEXT NOT NULL,
                    attempt_count INTEGER NOT NULL DEFAULT 0,
                    lease_until REAL,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL,
                    PRIMARY KEY(event_ref, destination_ref)
                );
                CREATE TABLE IF NOT EXISTS supervisor_memory (
                    memory_ref TEXT PRIMARY KEY,
                    scope TEXT NOT NULL,
                    scope_ref TEXT,
                    approved_at REAL NOT NULL,
                    review_at REAL NOT NULL,
                    expires_at REAL NOT NULL,
                    active INTEGER NOT NULL DEFAULT 1,
                    entry_json TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS supervisor_memory_scope
                    ON supervisor_memory(scope, scope_ref, active, review_at, expires_at);
                """
            )
        finally:
            connection.close()
        os.chmod(self.path, 0o600)

    @contextmanager
    def _transaction(self) -> Iterator[sqlite3.Connection]:
        connection = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        connection.row_factory = sqlite3.Row
        try:
            connection.execute("BEGIN IMMEDIATE")
            yield connection
            connection.execute("COMMIT")
        except BaseException:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
            raise
        finally:
            connection.close()

    @staticmethod
    def _policy_json(policy: BudgetPolicy) -> str:
        return json.dumps(policy.model_dump(mode="json"), sort_keys=True, separators=(",", ":"))

    def reserve(
        self,
        task_id: str,
        policy: BudgetPolicy,
        *,
        now: datetime | None = None,
    ):
        if not isinstance(task_id, str) or _TASK_ID.fullmatch(task_id) is None:
            raise BudgetAdmissionError("task_id_invalid")
        if policy.provider_hard_cap_confirmed is not True:
            raise BudgetAdmissionError("provider_hard_cap_required")
        requested = _as_utc(now)
        utc_day = requested.date().isoformat()
        policy_json = self._policy_json(policy)
        task_cost = policy.task_cost_micros
        run_id = str(uuid.uuid4())

        with self._transaction() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO budget_days (utc_day, policy_json) VALUES (?, ?)",
                (utc_day, policy_json),
            )
            day = connection.execute(
                "SELECT * FROM budget_days WHERE utc_day = ?", (utc_day,)
            ).fetchone()
            if day["policy_json"] != policy_json:
                raise BudgetAdmissionError("budget_policy_changed")
            if day["accounting_unknown"]:
                raise BudgetAdmissionError("usage_accounting_unknown")
            if (
                day["calls_spent"] + day["calls_reserved"] + policy.max_task_calls
                > policy.max_calls_per_day
            ):
                raise BudgetAdmissionError("daily_call_limit_reached")
            if (
                day["cost_spent_micros"] + day["cost_reserved_micros"] + task_cost
                > policy.daily_cost_micros
            ):
                raise BudgetAdmissionError("daily_cost_limit_reached")
            connection.execute(
                "INSERT INTO supervisor_runs "
                "(run_id, task_id, utc_day, status, reserved_calls, reserved_cost_micros, "
                "usage_status, created_at) VALUES (?, ?, ?, 'reserved', ?, ?, 'pending', ?)",
                (run_id, task_id, utc_day, policy.max_task_calls, task_cost, requested.timestamp()),
            )
            connection.execute(
                "UPDATE budget_days SET calls_reserved = calls_reserved + ?, "
                "cost_reserved_micros = cost_reserved_micros + ? WHERE utc_day = ?",
                (policy.max_task_calls, task_cost, utc_day),
            )
        return BudgetReservation(
            run_id=run_id,
            task_id=task_id,
            utc_day=utc_day,
            reserved_calls=policy.max_task_calls,
            reserved_cost_usd=_money(task_cost),
        )

    def mark_started(self, run_id: str, *, now: datetime | None = None) -> None:
        at = _as_utc(now).timestamp()
        with self._transaction() as connection:
            updated = connection.execute(
                "UPDATE supervisor_runs SET status='running', started_at=? "
                "WHERE run_id=? AND status='reserved'",
                (at, run_id),
            )
            if updated.rowcount != 1:
                raise ValueError("reservation_not_open")

    def release_unstarted(self, run_id: str, *, finished_at: datetime | None = None) -> None:
        """Release admission only when the external process never started."""
        finished = _as_utc(finished_at).timestamp()
        with self._transaction() as connection:
            run = connection.execute(
                "SELECT * FROM supervisor_runs WHERE run_id=? AND status='reserved' "
                "AND started_at IS NULL",
                (run_id,),
            ).fetchone()
            if run is None:
                raise ValueError("reservation_not_unstarted")
            connection.execute(
                "UPDATE supervisor_runs SET status='not_started', usage_status='not_started', "
                "finished_at=? WHERE run_id=?",
                (finished, run_id),
            )
            connection.execute(
                "UPDATE budget_days SET calls_reserved=calls_reserved-?, "
                "cost_reserved_micros=cost_reserved_micros-? WHERE utc_day=?",
                (run["reserved_calls"], run["reserved_cost_micros"], run["utc_day"]),
            )

    def register_task(self, task: ScheduledTask, *, now: datetime | None = None) -> None:
        if not isinstance(task, ScheduledTask):
            raise ValueError("task_definition_invalid")
        requested = _as_utc(now)
        next_due = next_daily_occurrence(
            task.local_time,
            task.timezone,
            after=requested,
        ).timestamp()
        values = (
            task.local_time,
            task.timezone,
            int(task.enabled),
            task.max_attempts,
            task.max_duration_seconds,
            task.misfire_grace_seconds,
            task.destination_ref,
        )
        with self._transaction() as connection:
            existing = connection.execute(
                "SELECT local_time, timezone, enabled, max_attempts, max_duration_seconds, "
                "misfire_grace_seconds, destination_ref FROM supervisor_tasks WHERE task_id=?",
                (task.task_id,),
            ).fetchone()
            if existing is None:
                connection.execute(
                    "INSERT INTO supervisor_tasks "
                    "(task_id, local_time, timezone, enabled, max_attempts, max_duration_seconds, "
                    "misfire_grace_seconds, destination_ref, next_due_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (task.task_id, *values, next_due),
                )
            elif tuple(existing) != values:
                connection.execute(
                    "UPDATE supervisor_tasks SET local_time=?, timezone=?, enabled=?, "
                    "max_attempts=?, max_duration_seconds=?, misfire_grace_seconds=?, "
                    "destination_ref=?, next_due_at=?, last_status='rescheduled' WHERE task_id=?",
                    (*values, next_due, task.task_id),
                )

    def task_status(self, task_id: str) -> dict:
        if not isinstance(task_id, str) or _TASK_ID.fullmatch(task_id) is None:
            raise ValueError("task_id_invalid")
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            row = connection.execute(
                "SELECT task_id, local_time, timezone, enabled, max_attempts, "
                "max_duration_seconds, misfire_grace_seconds, destination_ref, next_due_at, "
                "last_status FROM supervisor_tasks WHERE task_id=?",
                (task_id,),
            ).fetchone()
        finally:
            connection.close()
        if row is None:
            raise ValueError("task_not_found")
        result = dict(row)
        result["enabled"] = bool(result["enabled"])
        result["next_due_at"] = datetime.fromtimestamp(result["next_due_at"], timezone.utc)
        return result

    def claim_due_task(
        self,
        task_id: str,
        *,
        now: datetime | None = None,
    ) -> TaskClaim | None:
        if not isinstance(task_id, str) or _TASK_ID.fullmatch(task_id) is None:
            raise ValueError("task_id_invalid")
        requested = _as_utc(now)
        now_epoch = requested.timestamp()
        with self._transaction() as connection:
            task = connection.execute(
                "SELECT * FROM supervisor_tasks WHERE task_id=?", (task_id,)
            ).fetchone()
            if task is None:
                raise ValueError("task_not_found")
            if not task["enabled"]:
                return None

            expired = connection.execute(
                "SELECT occurrence_id, current_attempt_id FROM task_occurrences "
                "WHERE task_id=? AND status='in_progress' AND lease_until<=?",
                (task_id, now_epoch),
            ).fetchall()
            for occurrence in expired:
                if occurrence["current_attempt_id"] is not None:
                    connection.execute(
                        "UPDATE task_attempts SET status='unknown', finished_at=? "
                        "WHERE attempt_id=? AND status='in_progress'",
                        (now_epoch, occurrence["current_attempt_id"]),
                    )
                connection.execute(
                    "UPDATE task_occurrences SET status='unknown', retry_at=NULL, "
                    "lease_until=NULL, finished_at=? WHERE occurrence_id=?",
                    (now_epoch, occurrence["occurrence_id"]),
                )
            if expired:
                connection.execute(
                    "UPDATE supervisor_tasks SET last_status='unknown' WHERE task_id=?",
                    (task_id,),
                )

            occurrence = connection.execute(
                "SELECT * FROM task_occurrences WHERE task_id=? AND status='failed' "
                "AND attempt_count < ? AND retry_at <= ? ORDER BY scheduled_for LIMIT 1",
                (task_id, task["max_attempts"], now_epoch),
            ).fetchone()

            if occurrence is None:
                scheduled_for = task["next_due_at"]
                if scheduled_for > now_epoch:
                    return None
                if now_epoch - scheduled_for > task["misfire_grace_seconds"]:
                    occurrence_id = str(uuid.uuid4())
                    connection.execute(
                        "INSERT OR IGNORE INTO task_occurrences "
                        "(occurrence_id, task_id, scheduled_for, status, created_at, finished_at) "
                        "VALUES (?, ?, ?, 'skipped', ?, ?)",
                        (occurrence_id, task_id, scheduled_for, now_epoch, now_epoch),
                    )
                    next_due = next_daily_occurrence(
                        task["local_time"], task["timezone"], after=requested
                    ).timestamp()
                    connection.execute(
                        "UPDATE supervisor_tasks SET next_due_at=?, last_status='missed_run' "
                        "WHERE task_id=?",
                        (next_due, task_id),
                    )
                    return None

                occurrence_id = str(uuid.uuid4())
                connection.execute(
                    "INSERT OR IGNORE INTO task_occurrences "
                    "(occurrence_id, task_id, scheduled_for, status, created_at) "
                    "VALUES (?, ?, ?, 'ready', ?)",
                    (occurrence_id, task_id, scheduled_for, now_epoch),
                )
                occurrence = connection.execute(
                    "SELECT * FROM task_occurrences WHERE task_id=? AND scheduled_for=?",
                    (task_id, scheduled_for),
                ).fetchone()
                next_due = next_daily_occurrence(
                    task["local_time"], task["timezone"], after=requested
                ).timestamp()
                connection.execute(
                    "UPDATE supervisor_tasks SET next_due_at=?, last_status='claimed' "
                    "WHERE task_id=?",
                    (next_due, task_id),
                )

            if occurrence["status"] == "in_progress":
                return None
            if occurrence["status"] == "failed" and (
                occurrence["retry_at"] is None or occurrence["retry_at"] > now_epoch
            ):
                return None
            if occurrence["status"] not in {"ready", "failed"}:
                return None

            attempt_no = occurrence["attempt_count"] + 1
            if attempt_no > task["max_attempts"]:
                connection.execute(
                    "UPDATE task_occurrences SET status='failed', retry_at=NULL, finished_at=? "
                    "WHERE occurrence_id=?",
                    (now_epoch, occurrence["occurrence_id"]),
                )
                connection.execute(
                    "UPDATE supervisor_tasks SET last_status='failed' WHERE task_id=?",
                    (task_id,),
                )
                return None

            attempt_id = str(uuid.uuid4())
            lease_until = now_epoch + task["max_duration_seconds"] + 30
            connection.execute(
                "INSERT INTO task_attempts "
                "(attempt_id, occurrence_id, attempt_no, status, started_at) "
                "VALUES (?, ?, ?, 'in_progress', ?)",
                (attempt_id, occurrence["occurrence_id"], attempt_no, now_epoch),
            )
            connection.execute(
                "UPDATE task_occurrences SET status='in_progress', attempt_count=?, "
                "retry_at=NULL, lease_until=?, current_attempt_id=?, finished_at=NULL "
                "WHERE occurrence_id=?",
                (attempt_no, lease_until, attempt_id, occurrence["occurrence_id"]),
            )
            connection.execute(
                "UPDATE supervisor_tasks SET last_status='in_progress' WHERE task_id=?",
                (task_id,),
            )
            return TaskClaim(
                attempt_id=attempt_id,
                occurrence_id=occurrence["occurrence_id"],
                task_id=task_id,
                scheduled_for=datetime.fromtimestamp(occurrence["scheduled_for"], timezone.utc),
                attempt=attempt_no,
                lease_until=datetime.fromtimestamp(lease_until, timezone.utc),
            )

    def finish_task_attempt(
        self,
        attempt_id: str,
        outcome: str,
        *,
        result_digest: str | None = None,
        finished_at: datetime | None = None,
    ) -> None:
        outcomes = {"completed", "failed", "unknown", "skipped", "delivery_uncertain"}
        if outcome not in outcomes:
            raise ValueError("task_outcome_invalid")
        if result_digest is not None and (
            not isinstance(result_digest, str) or _SHA256.fullmatch(result_digest) is None
        ):
            raise ValueError("result_digest_invalid")
        finished = _as_utc(finished_at)
        finished_epoch = finished.timestamp()
        with self._transaction() as connection:
            attempt = connection.execute(
                "SELECT a.*, o.task_id, o.occurrence_id, o.attempt_count, t.max_attempts "
                "FROM task_attempts AS a JOIN task_occurrences AS o "
                "ON o.occurrence_id=a.occurrence_id JOIN supervisor_tasks AS t "
                "ON t.task_id=o.task_id WHERE a.attempt_id=? AND a.status='in_progress'",
                (attempt_id,),
            ).fetchone()
            if attempt is None:
                raise ValueError("task_attempt_not_open")
            retry_at = None
            occurrence_status = outcome
            occurrence_finished = finished_epoch
            if outcome == "failed" and attempt["attempt_count"] < attempt["max_attempts"]:
                retry_seconds = min(60 * (2 ** (attempt["attempt_no"] - 1)), 300)
                retry_at = finished_epoch + retry_seconds
                occurrence_finished = None
            connection.execute(
                "UPDATE task_attempts SET status=?, finished_at=?, result_digest=? "
                "WHERE attempt_id=?",
                (outcome, finished_epoch, result_digest, attempt_id),
            )
            connection.execute(
                "UPDATE task_occurrences SET status=?, retry_at=?, lease_until=NULL, "
                "current_attempt_id=NULL, finished_at=? WHERE occurrence_id=? "
                "AND current_attempt_id=?",
                (
                    occurrence_status,
                    retry_at,
                    occurrence_finished,
                    attempt["occurrence_id"],
                    attempt_id,
                ),
            )
            connection.execute(
                "UPDATE supervisor_tasks SET last_status=? WHERE task_id=?",
                (outcome, attempt["task_id"]),
            )

    def record_incident(
        self,
        *,
        account_ref: str,
        mode: str,
        source_type: str,
        subject: str,
        state: str,
        now: datetime | None = None,
    ) -> IncidentTransition:
        if not isinstance(account_ref, str) or _ACCOUNT_REF.fullmatch(account_ref) is None:
            raise ValueError("account_ref_invalid")
        if mode not in {"paper", "live"}:
            raise ValueError("mode_invalid")
        if source_type not in _INCIDENT_SOURCES:
            raise ValueError("incident_source_invalid")
        if not isinstance(subject, str) or _INCIDENT_SUBJECT.fullmatch(subject) is None:
            raise ValueError("incident_subject_invalid")
        if not isinstance(state, str) or _INCIDENT_STATE.fullmatch(state) is None:
            raise ValueError("incident_state_invalid")
        observed = _as_utc(now).timestamp()
        identity_material = json.dumps(
            [account_ref, mode, source_type, subject], separators=(",", ":")
        )
        incident_ref = hashlib.sha256(identity_material.encode("utf-8")).hexdigest()[:32]
        state_digest = hashlib.sha256(state.encode("utf-8")).hexdigest()
        with self._transaction() as connection:
            current = connection.execute(
                "SELECT version, state_digest FROM supervisor_incidents WHERE incident_ref=?",
                (incident_ref,),
            ).fetchone()
            if current is None:
                version = 1
                changed = True
                connection.execute(
                    "INSERT INTO supervisor_incidents "
                    "(incident_ref, version, state_digest, first_seen_at, last_seen_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (incident_ref, version, state_digest, observed, observed),
                )
            elif current["state_digest"] == state_digest:
                version = current["version"]
                changed = False
                connection.execute(
                    "UPDATE supervisor_incidents SET last_seen_at=? WHERE incident_ref=?",
                    (observed, incident_ref),
                )
            else:
                version = current["version"] + 1
                changed = True
                connection.execute(
                    "UPDATE supervisor_incidents SET version=?, state_digest=?, last_seen_at=? "
                    "WHERE incident_ref=?",
                    (version, state_digest, observed, incident_ref),
                )
            event_ref = hashlib.sha256(
                f"{incident_ref}:{version}:{state_digest}".encode("ascii")
            ).hexdigest()[:32]
            if changed:
                connection.execute(
                    "INSERT INTO supervisor_incident_events "
                    "(event_ref, incident_ref, version, state_digest, created_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (event_ref, incident_ref, version, state_digest, observed),
                )
        return IncidentTransition(
            incident_ref=incident_ref,
            event_ref=event_ref,
            version=version,
            changed=changed,
            state_digest=state_digest,
        )

    def approve_memory(self, entry: MemoryContextEntry) -> None:
        """Persist operator-approved advisory context outside TAI's execution store."""
        if not isinstance(entry, MemoryContextEntry):
            raise ValueError("memory_entry_invalid")
        payload = entry.model_dump_json()
        with self._transaction() as connection:
            existing = connection.execute(
                "SELECT entry_json FROM supervisor_memory WHERE memory_ref=?",
                (entry.memory_ref,),
            ).fetchone()
            if existing is not None:
                if existing["entry_json"] != payload:
                    raise ValueError("memory_ref_conflict")
                connection.execute(
                    "UPDATE supervisor_memory SET active=1 WHERE memory_ref=?",
                    (entry.memory_ref,),
                )
                return
            connection.execute(
                "INSERT INTO supervisor_memory "
                "(memory_ref, scope, scope_ref, approved_at, review_at, expires_at, active, entry_json) "
                "VALUES (?, ?, ?, ?, ?, ?, 1, ?)",
                (
                    entry.memory_ref,
                    entry.scope,
                    entry.scope_ref,
                    entry.approved_at.timestamp(),
                    entry.review_at.timestamp(),
                    entry.expires_at.timestamp(),
                    payload,
                ),
            )

    def read_approved_memory(
        self,
        *,
        mode: str,
        account_ref: str | None,
        now: datetime | None = None,
    ) -> list[MemoryContextEntry]:
        if mode not in {"paper", "live"}:
            raise ValueError("mode_invalid")
        if account_ref is not None and (
            not isinstance(account_ref, str) or _ACCOUNT_REF.fullmatch(account_ref) is None
        ):
            raise ValueError("account_ref_invalid")
        observed = _as_utc(now).timestamp()
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            if account_ref is None:
                rows = connection.execute(
                    "SELECT entry_json FROM supervisor_memory WHERE active=1 AND scope='project' "
                    "AND approved_at<=? AND review_at>? AND expires_at>? "
                    "ORDER BY approved_at, memory_ref LIMIT 20",
                    (observed, observed, observed),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT entry_json FROM supervisor_memory WHERE active=1 "
                    "AND approved_at<=? AND review_at>? AND expires_at>? "
                    "AND (scope='project' OR (scope=? AND scope_ref=?)) "
                    "ORDER BY approved_at, memory_ref LIMIT 20",
                    (observed, observed, observed, mode, account_ref),
                ).fetchall()
        finally:
            connection.close()
        return [MemoryContextEntry.model_validate_json(row["entry_json"]) for row in rows]

    def revoke_memory(self, memory_ref: str) -> None:
        if not isinstance(memory_ref, str) or re.fullmatch(r"[0-9a-f]{32}", memory_ref) is None:
            raise ValueError("memory_ref_invalid")
        with self._transaction() as connection:
            updated = connection.execute(
                "UPDATE supervisor_memory SET active=0 WHERE memory_ref=? AND active=1",
                (memory_ref,),
            )
            if updated.rowcount != 1:
                raise ValueError("memory_entry_not_active")

    def begin_delivery(
        self,
        event_ref: str,
        destination_ref: str,
        content_digest: str,
        *,
        now: datetime | None = None,
        lease_seconds: int = 30,
    ) -> dict:
        if not isinstance(event_ref, str) or _EVENT_REF.fullmatch(event_ref) is None:
            raise ValueError("event_ref_invalid")
        if not isinstance(destination_ref, str) or _TASK_ID.fullmatch(destination_ref) is None:
            raise ValueError("destination_ref_invalid")
        if not isinstance(content_digest, str) or _SHA256.fullmatch(content_digest) is None:
            raise ValueError("content_digest_invalid")
        if type(lease_seconds) is not int or not 1 <= lease_seconds <= 300:
            raise ValueError("delivery_lease_invalid")
        requested = _as_utc(now)
        now_epoch = requested.timestamp()
        lease_until = now_epoch + lease_seconds
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT * FROM supervisor_deliveries WHERE event_ref=? AND destination_ref=?",
                (event_ref, destination_ref),
            ).fetchone()
            if row is None:
                connection.execute(
                    "INSERT INTO supervisor_deliveries "
                    "(event_ref, destination_ref, content_digest, status, attempt_count, "
                    "lease_until, created_at, updated_at) "
                    "VALUES (?, ?, ?, 'in_progress', 1, ?, ?, ?)",
                    (event_ref, destination_ref, content_digest, lease_until, now_epoch, now_epoch),
                )
                return {"status": "started", "attempt_count": 1}
            if row["status"] == "blocked":
                return {"status": "blocked", "attempt_count": row["attempt_count"]}
            if row["content_digest"] != content_digest:
                connection.execute(
                    "UPDATE supervisor_deliveries SET status='delivery_uncertain', "
                    "lease_until=NULL, updated_at=? WHERE event_ref=? AND destination_ref=?",
                    (now_epoch, event_ref, destination_ref),
                )
                return {"status": "delivery_uncertain", "attempt_count": row["attempt_count"]}
            if row["status"] == "confirmed":
                return {"status": "confirmed", "attempt_count": row["attempt_count"]}
            if row["status"] == "in_progress":
                if row["lease_until"] is not None and row["lease_until"] > now_epoch:
                    return {"status": "busy", "attempt_count": row["attempt_count"]}
                connection.execute(
                    "UPDATE supervisor_deliveries SET status='delivery_uncertain', "
                    "lease_until=NULL, updated_at=? WHERE event_ref=? AND destination_ref=?",
                    (now_epoch, event_ref, destination_ref),
                )
                return {"status": "delivery_uncertain", "attempt_count": row["attempt_count"]}
            if row["status"] == "delivery_uncertain":
                return {"status": "delivery_uncertain", "attempt_count": row["attempt_count"]}
            if row["status"] == "failed":
                if row["attempt_count"] >= 2:
                    return {"status": "failed", "attempt_count": row["attempt_count"]}
                connection.execute(
                    "UPDATE supervisor_deliveries SET status='in_progress', attempt_count=?, "
                    "lease_until=?, updated_at=? WHERE event_ref=? AND destination_ref=?",
                    (row["attempt_count"] + 1, lease_until, now_epoch, event_ref, destination_ref),
                )
                return {"status": "started", "attempt_count": row["attempt_count"] + 1}
            return {"status": row["status"], "attempt_count": row["attempt_count"]}

    def block_delivery(
        self,
        event_ref: str,
        destination_ref: str,
        *,
        now: datetime | None = None,
    ) -> None:
        if not isinstance(event_ref, str) or _EVENT_REF.fullmatch(event_ref) is None:
            raise ValueError("event_ref_invalid")
        if not isinstance(destination_ref, str) or _TASK_ID.fullmatch(destination_ref) is None:
            raise ValueError("destination_ref_invalid")
        observed = _as_utc(now).timestamp()
        with self._transaction() as connection:
            connection.execute(
                "INSERT OR IGNORE INTO supervisor_deliveries "
                "(event_ref, destination_ref, status, attempt_count, created_at, updated_at) "
                "VALUES (?, ?, 'blocked', 0, ?, ?)",
                (event_ref, destination_ref, observed, observed),
            )

    def finish_delivery(
        self,
        event_ref: str,
        destination_ref: str,
        content_digest: str,
        status: str,
        *,
        now: datetime | None = None,
    ) -> None:
        if status not in {"confirmed", "failed", "delivery_uncertain"}:
            raise ValueError("delivery_status_invalid")
        observed = _as_utc(now).timestamp()
        with self._transaction() as connection:
            row = connection.execute(
                "SELECT status, content_digest FROM supervisor_deliveries "
                "WHERE event_ref=? AND destination_ref=?",
                (event_ref, destination_ref),
            ).fetchone()
            if row is None or row["content_digest"] != content_digest:
                raise ValueError("delivery_attempt_not_open")
            if row["status"] == "delivery_uncertain" and status != "confirmed":
                raise ValueError("delivery_attempt_not_open")
            if row["status"] != "in_progress" and not (
                row["status"] == "delivery_uncertain" and status == "confirmed"
            ):
                raise ValueError("delivery_attempt_not_open")
            connection.execute(
                "UPDATE supervisor_deliveries SET status=?, lease_until=NULL, updated_at=? "
                "WHERE event_ref=? AND destination_ref=?",
                (status, observed, event_ref, destination_ref),
            )

    def delivery_status(self, event_ref: str, destination_ref: str) -> dict | None:
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            row = connection.execute(
                "SELECT event_ref, destination_ref, content_digest, status, attempt_count "
                "FROM supervisor_deliveries WHERE event_ref=? AND destination_ref=?",
                (event_ref, destination_ref),
            ).fetchone()
        finally:
            connection.close()
        return dict(row) if row is not None else None

    def settle(
        self,
        run_id: str,
        report: UsageReport | None,
        *,
        duration_seconds: float | None,
        finished_at: datetime | None = None,
    ) -> str:
        finished = _as_utc(finished_at)
        duration_valid = (
            isinstance(duration_seconds, (int, float))
            and not isinstance(duration_seconds, bool)
            and math.isfinite(duration_seconds)
            and duration_seconds >= 0
        )
        with self._transaction() as connection:
            run = connection.execute(
                "SELECT * FROM supervisor_runs WHERE run_id=?", (run_id,)
            ).fetchone()
            if run is None or run["status"] not in {"reserved", "running"}:
                raise ValueError("reservation_not_open")
            day = connection.execute(
                "SELECT * FROM budget_days WHERE utc_day=?", (run["utc_day"],)
            ).fetchone()
            policy = BudgetPolicy.model_validate_json(day["policy_json"])
            unknown = (
                not isinstance(report, UsageReport)
                or not duration_valid
                or report.provider != policy.provider
                or report.model != policy.model
            )
            if unknown:
                connection.execute(
                    "UPDATE supervisor_runs SET status='usage_unknown', usage_status='unknown', "
                    "duration_seconds=?, finished_at=? WHERE run_id=?",
                    (duration_seconds if duration_valid else None, finished.timestamp(), run_id),
                )
                connection.execute(
                    "UPDATE budget_days SET accounting_unknown=1 WHERE utc_day=?",
                    (run["utc_day"],),
                )
                return "unknown"

            assert report is not None
            actual_cost = _cost_micros(report.estimated_cost_usd)
            over_reservation = (
                report.api_calls > run["reserved_calls"]
                or actual_cost > run["reserved_cost_micros"]
                or report.api_calls > policy.max_task_calls
                or actual_cost > policy.task_cost_micros
            )
            over_daily = (
                day["calls_spent"] + report.api_calls > policy.max_calls_per_day
                or day["cost_spent_micros"] + actual_cost > policy.daily_cost_micros
            )
            tokens = {
                "input_tokens": report.input_tokens,
                "output_tokens": report.output_tokens,
                "cache_read_tokens": report.cache_read_tokens,
                "cache_write_tokens": report.cache_write_tokens,
                "reasoning_tokens": report.reasoning_tokens,
                "total_tokens": report.total_tokens,
                "main_api_calls": report.main_api_calls,
                "auxiliary_api_calls": report.auxiliary_api_calls,
            }
            status = "usage_exceeded_reservation" if over_reservation else report.outcome
            if not over_reservation and duration_seconds > policy.max_task_duration_seconds:
                status = "duration_exceeded"
            if over_daily and not over_reservation:
                status = "daily_limit_exceeded"
            connection.execute(
                "UPDATE supervisor_runs SET status=?, usage_status='complete', actual_calls=?, "
                "actual_cost_micros=?, duration_seconds=?, tokens_json=?, finished_at=? "
                "WHERE run_id=?",
                (
                    status,
                    report.api_calls,
                    actual_cost,
                    duration_seconds,
                    json.dumps(tokens, sort_keys=True),
                    finished.timestamp(),
                    run_id,
                ),
            )
            connection.execute(
                "UPDATE budget_days SET calls_reserved=calls_reserved-?, "
                "cost_reserved_micros=cost_reserved_micros-?, calls_spent=calls_spent+?, "
                "cost_spent_micros=cost_spent_micros+?, accounting_unknown=MAX(accounting_unknown, ?) "
                "WHERE utc_day=?",
                (
                    run["reserved_calls"],
                    run["reserved_cost_micros"],
                    report.api_calls,
                    actual_cost,
                    int(over_reservation),
                    run["utc_day"],
                ),
            )
            return status

    def reconcile_unknown(
        self,
        run_id: str,
        *,
        provider_calls: int,
        provider_cost_usd: Decimal | float | int,
        source_reference: str,
        reconciled_at: datetime | None = None,
    ) -> None:
        if type(provider_calls) is not int or provider_calls < 0:
            raise ValueError("provider_calls must be non-negative")
        if not isinstance(source_reference, str) or _SOURCE_REF.fullmatch(source_reference) is None:
            raise ValueError("source_reference_invalid")
        cost_micros = _cost_micros(provider_cost_usd)
        reconciled = _as_utc(reconciled_at).timestamp()
        with self._transaction() as connection:
            run = connection.execute(
                "SELECT * FROM supervisor_runs WHERE run_id=? "
                "AND status IN ('usage_unknown', 'usage_exceeded_reservation')",
                (run_id,),
            ).fetchone()
            if run is None:
                raise ValueError("unknown_run_not_reconcilable")
            reserved_calls = run["reserved_calls"] if run["status"] == "usage_unknown" else 0
            reserved_cost = run["reserved_cost_micros"] if run["status"] == "usage_unknown" else 0
            previous_calls = run["actual_calls"] or 0
            previous_cost = run["actual_cost_micros"] or 0
            connection.execute(
                "UPDATE supervisor_runs SET status='reconciled', usage_status='provider_reconciled', "
                "actual_calls=?, actual_cost_micros=?, reconciliation_ref=?, finished_at=? "
                "WHERE run_id=?",
                (provider_calls, cost_micros, source_reference, reconciled, run_id),
            )
            unresolved = connection.execute(
                "SELECT 1 FROM supervisor_runs WHERE utc_day=? "
                "AND status IN ('usage_unknown', 'usage_exceeded_reservation') LIMIT 1",
                (run["utc_day"],),
            ).fetchone()
            connection.execute(
                "UPDATE budget_days SET calls_reserved=calls_reserved-?, "
                "cost_reserved_micros=cost_reserved_micros-?, calls_spent=calls_spent-?+?, "
                "cost_spent_micros=cost_spent_micros-?+?, accounting_unknown=? WHERE utc_day=?",
                (
                    reserved_calls,
                    reserved_cost,
                    previous_calls,
                    provider_calls,
                    previous_cost,
                    cost_micros,
                    int(unresolved is not None),
                    run["utc_day"],
                ),
            )

    def summary(self, now: datetime | None = None) -> dict:
        utc_day = _as_utc(now).date().isoformat()
        connection = sqlite3.connect(self.path, timeout=10)
        connection.row_factory = sqlite3.Row
        try:
            day = connection.execute(
                "SELECT * FROM budget_days WHERE utc_day=?", (utc_day,)
            ).fetchone()
            if day is None:
                return {
                    "utc_day": utc_day,
                    "accounting_status": "known",
                    "calls_reserved": 0,
                    "calls_spent": 0,
                    "cost_reserved_usd": Decimal("0"),
                    "cost_spent_usd": Decimal("0"),
                    "tokens": dict.fromkeys(
                        (
                            "input_tokens",
                            "output_tokens",
                            "cache_read_tokens",
                            "cache_write_tokens",
                            "reasoning_tokens",
                            "total_tokens",
                        ),
                        0,
                    ),
                }
            rows = connection.execute(
                "SELECT tokens_json FROM supervisor_runs WHERE utc_day=? AND tokens_json IS NOT NULL",
                (utc_day,),
            ).fetchall()
        finally:
            connection.close()
        token_totals = dict.fromkeys(
            (
                "input_tokens",
                "output_tokens",
                "cache_read_tokens",
                "cache_write_tokens",
                "reasoning_tokens",
                "total_tokens",
            ),
            0,
        )
        for row in rows:
            values = json.loads(row["tokens_json"])
            for key in token_totals:
                token_totals[key] += values[key]
        return {
            "utc_day": utc_day,
            "accounting_status": "unknown" if day["accounting_unknown"] else "known",
            "calls_reserved": day["calls_reserved"],
            "calls_spent": day["calls_spent"],
            "cost_reserved_usd": _money(day["cost_reserved_micros"]),
            "cost_spent_usd": _money(day["cost_spent_micros"]),
            "tokens": token_totals,
        }
