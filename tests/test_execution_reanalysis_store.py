"""Persistent source deduplication and single-worker reanalysis claims."""

from concurrent.futures import ThreadPoolExecutor

from tradingagents.execution.audit import AuditLog
from tradingagents.execution.store import ExecutionStore


def _enqueue(store, source_id, *, ticker="AAPL", mode="paper", account="acct-a",
             kind="sec_8k", at=100.0):
    return store.enqueue_event_trigger(
        account_key=account,
        mode=mode,
        ticker=ticker,
        kind=kind,
        source_id=source_id,
        event_at=at,
        observed_at=at + 1,
        observed_session_date="2026-10-08",
        details={"form": "8-K"} if kind == "sec_8k" else {"move_pct": 5.0},
    )


def _claim(store, *, now=110.0, lease_seconds=60.0, session="2026-10-08"):
    return store.claim_reanalysis(
        "acct-a", "paper", now=now, lease_seconds=lease_seconds,
        execution_session_date=session, trade_date=session,
    )


def test_same_filing_is_deduplicated_after_store_reopen(tmp_path):
    path = tmp_path / "state.db"
    first = _enqueue(ExecutionStore(path), "0000000001-26-000001")
    duplicate = _enqueue(ExecutionStore(path), "0000000001-26-000001")

    assert first["created"] is True
    assert first["outcome"] == "queued"
    assert duplicate["created"] is False
    assert duplicate["outcome"] == "duplicate"
    assert duplicate["trigger_id"] == first["trigger_id"]
    assert duplicate["job_id"] == first["job_id"]


def test_new_triggers_merge_into_the_only_queued_or_running_ticker_job(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    first = _enqueue(store, "filing-1")
    second = _enqueue(store, "filing-2")

    assert second["outcome"] == "merged"
    assert second["job_id"] == first["job_id"]
    assert store.get_reanalysis_job(first["job_id"])["trigger_ids"] == [
        first["trigger_id"], second["trigger_id"]
    ]

    claim = _claim(store)
    third = _enqueue(store, "filing-3")
    assert claim is not None
    assert third["outcome"] == "merged"
    assert third["job_id"] == first["job_id"]
    job = store.get_reanalysis_job(first["job_id"])
    assert job["state"] == "running"
    assert job["trigger_ids"] == [
        first["trigger_id"], second["trigger_id"], third["trigger_id"]
    ]


def test_jobs_are_scoped_by_account_and_mode(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    paper = _enqueue(store, "filing-1")
    other_account = _enqueue(store, "filing-1", account="acct-b")
    live = _enqueue(store, "filing-1", mode="live")

    assert len({paper["job_id"], other_account["job_id"], live["job_id"]}) == 3


def test_only_one_store_instance_can_claim_a_job_and_expired_claim_recovers(tmp_path):
    path = tmp_path / "state.db"
    _enqueue(ExecutionStore(path), "filing-1")

    def claim(_):
        return _claim(ExecutionStore(path), now=110, lease_seconds=60)

    with ThreadPoolExecutor(max_workers=2) as pool:
        claims = list(pool.map(claim, range(2)))

    active = [item for item in claims if item is not None]
    assert len(active) == 1
    original = active[0]
    assert _claim(ExecutionStore(path), now=169, lease_seconds=60) is None
    recovered = _claim(ExecutionStore(path), now=170, lease_seconds=60)
    assert recovered is not None
    assert recovered["claim_id"] != original["claim_id"]
    assert not ExecutionStore(path).complete_reanalysis(
        recovered["job_id"], original["claim_id"], result="completed",
        at=171, intent_id=None,
    )
    assert ExecutionStore(path).complete_reanalysis(
        recovered["job_id"], recovered["claim_id"], result="completed",
        at=172, intent_id="intent-a",
    )
    assert ExecutionStore(path).get_reanalysis_job(recovered["job_id"])["state"] == "completed"


def test_budget_notice_is_atomic_and_unique_per_account_mode_and_session(tmp_path):
    path = tmp_path / "state.db"
    store = ExecutionStore(path)

    def reserve(_):
        return ExecutionStore(path).reserve_event_budget_notice(
            "acct-a", "paper", "2026-10-08", at=100
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(reserve, range(2)))

    assert sorted(results) == [False, True]
    assert store.reserve_event_budget_notice("acct-a", "paper", "2026-10-09", at=200)
    assert store.reserve_event_budget_notice("acct-a", "live", "2026-10-08", at=200)


def test_deferred_job_waits_for_next_session_and_claim_can_be_renewed(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    queued = _enqueue(store, "filing-1")
    claim = _claim(store)

    assert claim is not None
    assert store.renew_reanalysis_claim(
        claim["job_id"], claim["claim_id"], now=120, lease_seconds=60
    )
    assert store.defer_reanalysis(
        claim["job_id"], claim["claim_id"], reason="daily_cap", not_before=500
    )
    assert _claim(store, now=499) is None
    resumed = _claim(store, now=500, session="2026-10-09")

    assert resumed is not None
    assert resumed["job_id"] == queued["job_id"]
    assert resumed["execution_session_date"] == "2026-10-09"


def test_expired_claim_cannot_mark_an_analysis_started(tmp_path):
    store = ExecutionStore(tmp_path / "state.db")
    _enqueue(store, "filing-1", at=100)
    claim = _claim(store, now=102, lease_seconds=5)

    assert claim is not None
    assert not store.mark_reanalysis_started(
        claim["job_id"], claim["claim_id"], at=107,
    )
    recovered = _claim(store, now=107, lease_seconds=60)
    assert recovered is not None
    assert recovered["claim_id"] != claim["claim_id"]
    assert store.mark_reanalysis_started(
        recovered["job_id"], recovered["claim_id"], at=107,
    )


def test_event_reanalysis_baseline_and_audit_are_atomic_across_connections(tmp_path):
    path = tmp_path / "state.db"

    def arm(at):
        return ExecutionStore(path).arm_event_reanalysis(
            "acct-a", "paper", armed_at=at,
        )

    with ThreadPoolExecutor(max_workers=2) as pool:
        results = list(pool.map(arm, (100.0, 200.0)))

    assert sorted(created for _at, created in results) == [False, True]
    assert {at for at, _created in results} in ({100.0}, {200.0})
    audit = AuditLog(ExecutionStore(path))
    assert sum(event["type"] == "event_reanalysis_armed" for event in audit.events()) == 1
    assert audit.verify() == (True, None)
