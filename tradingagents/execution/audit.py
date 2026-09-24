"""Append-only, hash-chained audit log stored alongside the execution state."""

from __future__ import annotations

import hashlib
import json
import time

from tradingagents.execution.store import ExecutionStore

_GENESIS = "0" * 64


def _digest(prev_hash: str, at: float, event_type: str, intent_id: str | None, payload_json: str) -> str:
    material = json.dumps([prev_hash, at, event_type, intent_id, payload_json], separators=(",", ":"))
    return hashlib.sha256(material.encode()).hexdigest()


class AuditLog:
    def __init__(self, store: ExecutionStore):
        self.store = store

    def append(self, event_type: str, payload: dict, intent_id: str | None = None) -> None:
        payload_json = json.dumps(payload, sort_keys=True, default=str)
        at = time.time()
        with self.store.connect() as conn:
            row = conn.execute("SELECT hash FROM audit ORDER BY seq DESC LIMIT 1").fetchone()
            prev_hash = row["hash"] if row else _GENESIS
            conn.execute(
                "INSERT INTO audit (at, type, intent_id, payload_json, prev_hash, hash) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (at, event_type, intent_id, payload_json, prev_hash,
                 _digest(prev_hash, at, event_type, intent_id, payload_json)),
            )

    def verify(self) -> tuple[bool, int | None]:
        """(True, None) when the chain is intact, else (False, first bad seq)."""
        prev_hash = _GENESIS
        with self.store.connect() as conn:
            rows = conn.execute("SELECT * FROM audit ORDER BY seq").fetchall()
        for row in rows:
            expected = _digest(prev_hash, row["at"], row["type"], row["intent_id"], row["payload_json"])
            if row["prev_hash"] != prev_hash or row["hash"] != expected:
                return False, row["seq"]
            prev_hash = row["hash"]
        return True, None

    def events(self, intent_id: str | None = None) -> list[dict]:
        query, args = "SELECT * FROM audit", ()
        if intent_id is not None:
            query, args = query + " WHERE intent_id = ?", (intent_id,)
        with self.store.connect() as conn:
            rows = conn.execute(query + " ORDER BY seq", args).fetchall()
        return [{"seq": r["seq"], "at": r["at"], "type": r["type"], "intent_id": r["intent_id"],
                 "payload": json.loads(r["payload_json"])} for r in rows]
