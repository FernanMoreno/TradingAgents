"""Build a sanitized snapshot without mutating or migrating TAI execution state."""

from __future__ import annotations

import hashlib
import math
import sqlite3
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from tradingagents.execution.audit_integrity import verify_chain
from tradingagents.supervisor.models import (
    ObservationSource,
    ProjectProgress,
    SupervisorSnapshot,
    WatchSummary,
)
from tradingagents.supervisor.project_status import read_project_progress

_SAFE_CONDITIONS = {
    "market:spy_drop": "market_spy_drop",
    "market:vix_high": "market_vix_high",
}
_MAX_FUTURE_SKEW_SECONDS = 5.0


def _timestamp(value: Any) -> datetime | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if not math.isfinite(value) or value < 0:
        return None
    try:
        return datetime.fromtimestamp(value, timezone.utc)
    except (OverflowError, OSError, ValueError):
        return None


def _unknown_snapshot(
    *,
    mode: str,
    generated_at: datetime,
    warning: str,
    freshness: str = "unknown",
    project_source: ObservationSource | None = None,
    project_progress: list[ProjectProgress] | None = None,
    project_warning: str | None = None,
) -> SupervisorSnapshot:
    warnings = [warning]
    if project_warning is not None:
        warnings.append(project_warning)
    sources = [
        ObservationSource(
            name="execution_store",
            reference="execution_state",
            observed_at=None,
            freshness=freshness,
        )
    ]
    if project_source is not None:
        sources.append(project_source)
    return SupervisorSnapshot(
        generated_at=generated_at,
        mode=mode,
        account_scope="unknown",
        sources=sources,
        audit_integrity="unknown",
        execution_summary=None,
        watch_summary=None,
        project_progress=project_progress,
        warnings=warnings,
    )


def _audit_status(connection: sqlite3.Connection) -> tuple[str, int | None]:
    try:
        rows = connection.execute(
            "SELECT seq, at, type, intent_id, payload_json, prev_hash, hash FROM audit ORDER BY seq"
        ).fetchall()
    except sqlite3.Error:
        return "unknown", None
    valid, invalid_seq = verify_chain(rows)
    return ("valid", None) if valid else ("invalid", invalid_seq)


def _condition_name(key: str) -> str | None:
    if key in _SAFE_CONDITIONS:
        return _SAFE_CONDITIONS[key]
    if key.startswith("ticker_loss:"):
        ticker = key.partition(":")[2]
        if ticker and ticker == ticker.strip().upper() and len(ticker) <= 16:
            return "ticker_loss"
    return None


def build_snapshot(
    database: str | Path,
    *,
    mode: str,
    now: datetime | None = None,
    max_age_seconds: int = 300,
    project_root: str | Path | None = None,
) -> SupervisorSnapshot:
    """Read a fixed allowlist from ``database`` in SQLite read-only mode.

    The execution intents do not bind their rows to an account key, so this
    first snapshot deliberately omits account-level intent counts.
    """
    if mode not in {"paper", "live"}:
        raise ValueError("mode must be paper or live")
    if type(max_age_seconds) is not int or max_age_seconds < 1:
        raise ValueError("max_age_seconds must be a positive integer")
    generated_at = now or datetime.now(timezone.utc)
    if generated_at.tzinfo is None:
        raise ValueError("now must include a timezone")
    generated_at = generated_at.astimezone(timezone.utc)

    project_progress: list[ProjectProgress] | None = None
    project_source: ObservationSource | None = None
    project_warning: str | None = None
    try:
        if project_root is None:
            raise ValueError("project root not configured")
        project_progress = read_project_progress(project_root)
        project_source = ObservationSource(
            name="project_specs",
            reference="allowlisted_spec_metadata",
            observed_at=generated_at,
            freshness="unknown",
        )
    except (OSError, RuntimeError, ValueError):
        project_warning = "project_status_unavailable"

    try:
        db_path = Path(database).expanduser().resolve(strict=True)
        connection = sqlite3.connect(
            f"{db_path.as_uri()}?mode=ro",
            uri=True,
            timeout=1,
            isolation_level=None,
        )
    except (OSError, sqlite3.Error, ValueError):
        return _unknown_snapshot(
            mode=mode,
            generated_at=generated_at,
            warning="execution_store_unavailable",
            project_source=project_source,
            project_progress=project_progress,
            project_warning=project_warning,
        )

    connection.row_factory = sqlite3.Row
    warnings: list[str] = []
    observed_at: datetime | None = None
    freshness = "unknown"
    account_scope = "unknown"
    account_ref: str | None = None
    watch_summary: WatchSummary | None = None
    audit_integrity = "unknown"
    audit_invalid_seq: int | None = None
    try:
        connection.execute("PRAGMA query_only = ON")
        connection.execute("BEGIN")
        table_names = {
            row["name"]
            for row in connection.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            ).fetchall()
        }
        if not {"audit", "watch_state", "watch_conditions", "intents"}.issubset(table_names):
            raise sqlite3.DatabaseError("unsupported_execution_schema")

        audit_integrity, audit_invalid_seq = _audit_status(connection)
        if audit_integrity == "invalid":
            warnings.append("audit_integrity_invalid")
        elif audit_integrity == "unknown":
            warnings.append("execution_store_unavailable")

        account_rows = connection.execute(
            "SELECT account_key, last_pass_at, last_data_age_seconds, consecutive_failures "
            "FROM watch_state WHERE mode = ? ORDER BY account_key",
            (mode,),
        ).fetchall()
        if len(account_rows) > 1:
            account_scope = "ambiguous"
            warnings.append("ambiguous_account_scope")
        elif len(account_rows) == 1:
            account_row = account_rows[0]
            raw_account_key = account_row["account_key"]
            if (
                not isinstance(raw_account_key, str)
                or not raw_account_key.strip()
                or raw_account_key.startswith("unresolved:")
            ):
                warnings.append("account_scope_unavailable")
            else:
                account_scope = "bound"
                account_ref = hashlib.sha256(raw_account_key.encode("utf-8")).hexdigest()[:16]
                observed_at = _timestamp(account_row["last_pass_at"])
                data_age = account_row["last_data_age_seconds"]
                failure_count = account_row["consecutive_failures"]
                now_epoch = generated_at.timestamp()
                if (
                    observed_at is None
                    or observed_at.timestamp() > now_epoch + _MAX_FUTURE_SKEW_SECONDS
                    or isinstance(data_age, bool)
                    or (
                        data_age is not None
                        and (
                            not isinstance(data_age, (int, float))
                            or not math.isfinite(data_age)
                            or data_age < 0
                        )
                    )
                    or type(failure_count) is not int
                    or failure_count < 0
                ):
                    warnings.append("watch_timestamp_invalid")
                    freshness = "invalid"
                elif (
                    now_epoch - observed_at.timestamp() > max_age_seconds
                    or data_age is None
                    or data_age > max_age_seconds
                ):
                    warnings.append("stale_watch_state")
                    freshness = "stale"
                elif audit_integrity == "valid":
                    conditions = connection.execute(
                        "SELECT condition_key, active, observed_at FROM watch_conditions "
                        "WHERE account_key = ? AND mode = ? AND active = 1",
                        (raw_account_key, mode),
                    ).fetchall()
                    condition_counts: Counter[str] = Counter()
                    conditions_fresh = True
                    for condition in conditions:
                        name = _condition_name(condition["condition_key"])
                        condition_at = _timestamp(condition["observed_at"])
                        if name is None:
                            continue
                        if (
                            condition_at is None
                            or condition_at.timestamp() > now_epoch + _MAX_FUTURE_SKEW_SECONDS
                            or now_epoch - condition_at.timestamp() > max_age_seconds
                        ):
                            conditions_fresh = False
                            break
                        condition_counts[name] += 1
                    if not conditions_fresh:
                        warnings.append("stale_watch_state")
                        freshness = "stale"
                    else:
                        freshness = "fresh"
                        watch_summary = WatchSummary(
                            status="degraded" if failure_count else "healthy",
                            last_pass_at=observed_at,
                            data_age_seconds=data_age,
                            consecutive_failures=failure_count,
                            active_conditions=dict(condition_counts),
                        )
        else:
            warnings.append("account_scope_unavailable")

        if audit_integrity != "valid":
            watch_summary = None
            freshness = "invalid" if audit_integrity == "invalid" else "unknown"
            account_ref = None
            account_scope = "unknown"
        if account_scope == "bound":
            warnings.append("execution_account_scope_unbound")
    except (sqlite3.Error, TypeError, ValueError, KeyError):
        return _unknown_snapshot(
            mode=mode,
            generated_at=generated_at,
            warning="execution_store_unavailable",
            project_source=project_source,
            project_progress=project_progress,
            project_warning=project_warning,
        )
    finally:
        try:
            if connection.in_transaction:
                connection.execute("ROLLBACK")
        except sqlite3.Error:
            pass
        connection.close()

    warnings.extend([project_warning] if project_warning else [])
    sources = [
        ObservationSource(
            name="execution_store",
            reference="execution_state",
            observed_at=observed_at,
            freshness=freshness,
        )
    ]
    if project_source is not None:
        sources.append(project_source)
    return SupervisorSnapshot(
        generated_at=generated_at,
        mode=mode,
        account_ref=account_ref,
        account_scope=account_scope,
        sources=sources,
        audit_integrity=audit_integrity,
        audit_invalid_seq=audit_invalid_seq,
        execution_summary=None,
        watch_summary=watch_summary,
        project_progress=project_progress,
        warnings=warnings,
    )
