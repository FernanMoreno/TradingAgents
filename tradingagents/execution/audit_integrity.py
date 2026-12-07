"""Pure audit-chain primitives shared by readers and the append-only ledger."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Iterable, Mapping
from typing import Any

_GENESIS = "0" * 64


def _digest(prev_hash: str, at: float, event_type: str, intent_id: str | None, payload_json: str) -> str:
    material = json.dumps([prev_hash, at, event_type, intent_id, payload_json], separators=(",", ":"))
    return hashlib.sha256(material.encode()).hexdigest()


def verify_chain(rows: Iterable[Mapping[str, Any]]) -> tuple[bool, int | None]:
    """Validate ledger-ordered rows without opening a store or changing bytes."""
    prev_hash = _GENESIS
    for row in rows:
        expected = _digest(prev_hash, row["at"], row["type"], row["intent_id"], row["payload_json"])
        if row["prev_hash"] != prev_hash or row["hash"] != expected:
            return False, row["seq"]
        prev_hash = row["hash"]
    return True, None
