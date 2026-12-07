"""Local-only delivery is allowlisted, idempotent, and restart-safe."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

from tradingagents.supervisor.delivery import LocalDelivery
from tradingagents.supervisor.store import SupervisorStore

_EVENT = "0123456789abcdef0123456789abcdef"
_START = datetime(2026, 10, 7, 8, 0, tzinfo=timezone.utc)


def _delivery(tmp_path):
    directory = tmp_path / "notifications"
    directory.mkdir(mode=0o700)
    os.chmod(directory, 0o700)
    store = SupervisorStore(tmp_path / "supervisor.db")
    return LocalDelivery(store, {"local_summary": directory}), store, directory


def test_named_local_destination_writes_once_and_does_not_store_body_in_ledger(tmp_path):
    delivery, store, directory = _delivery(tmp_path)
    body = "TAI paper watch is healthy; source timestamp 2026-10-07T07:59:00Z."

    first = delivery.deliver(_EVENT, "local_summary", body, now=_START)
    second = delivery.deliver(_EVENT, "local_summary", body, now=_START + timedelta(seconds=1))

    assert first.status == "confirmed"
    assert second.status == "confirmed"
    assert first.content_digest == second.content_digest
    assert len(list(directory.glob("*.json"))) == 1
    saved = json.loads((directory / f"{_EVENT}.json").read_text(encoding="utf-8"))
    assert saved["report"] == body
    assert body not in str(store.delivery_status(_EVENT, "local_summary"))


def test_unallowlisted_destination_is_blocked_without_path_or_network_access(tmp_path):
    delivery, store, directory = _delivery(tmp_path)

    blocked = delivery.deliver(_EVENT, "telegram", "private report", now=_START)
    path_blocked = delivery.deliver(_EVENT, "../../secret", "private report", now=_START)

    assert blocked.status == "blocked"
    assert path_blocked.status == "blocked"
    assert list(directory.iterdir()) == []
    assert store.delivery_status(_EVENT, "telegram")["status"] == "blocked"


def test_uncertain_local_write_is_reconciled_from_exact_file_after_restart(monkeypatch, tmp_path):
    delivery, store, directory = _delivery(tmp_path)
    original_finish = store.finish_delivery
    calls = []

    def fail_after_atomic_write(*args, **kwargs):
        calls.append(True)
        if len(calls) == 1:
            raise OSError("simulated ledger interruption")
        return original_finish(*args, **kwargs)

    monkeypatch.setattr(store, "finish_delivery", fail_after_atomic_write)
    first = delivery.deliver(_EVENT, "local_summary", "one local report", now=_START)
    assert first.status == "delivery_uncertain"
    assert len(list(directory.glob("*.json"))) == 1

    restarted = LocalDelivery(SupervisorStore(store.path), {"local_summary": directory})
    recovered = restarted.deliver(
        _EVENT,
        "local_summary",
        "one local report",
        now=_START + timedelta(seconds=31),
    )

    assert recovered.status == "confirmed"
    assert len(list(directory.glob("*.json"))) == 1


def test_changed_content_for_same_event_is_uncertain_and_never_overwrites(tmp_path):
    delivery, _, directory = _delivery(tmp_path)
    first = delivery.deliver(_EVENT, "local_summary", "first report", now=_START)
    target = directory / f"{_EVENT}.json"
    original = target.read_bytes()

    changed = delivery.deliver(
        _EVENT,
        "local_summary",
        "different report",
        now=_START + timedelta(seconds=1),
    )

    assert first.status == "confirmed"
    assert changed.status == "delivery_uncertain"
    assert target.read_bytes() == original


def test_symlink_target_is_not_followed_or_overwritten(tmp_path):
    delivery, _, directory = _delivery(tmp_path)
    outside = tmp_path / "outside.json"
    outside.write_text("host-file-sentinel", encoding="utf-8")
    (directory / f"{_EVENT}.json").symlink_to(outside)

    result = delivery.deliver(_EVENT, "local_summary", "report", now=_START)

    assert result.status == "delivery_uncertain"
    assert outside.read_text(encoding="utf-8") == "host-file-sentinel"
