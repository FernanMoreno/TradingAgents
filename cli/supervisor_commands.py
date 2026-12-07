"""Commands for exporting a minimal, read-only supervisor snapshot."""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from contextlib import suppress
from pathlib import Path
from typing import Annotated

import typer

supervisor_app = typer.Typer(help="Export and run a bounded read-only supervisor task.")


def _write_private_snapshot(path: Path, payload: str) -> None:
    parent = path.expanduser().parent.resolve(strict=True)
    target = parent / path.name
    descriptor, temporary_name = tempfile.mkstemp(prefix=".tai-supervisor-", dir=parent)
    try:
        os.fchmod(descriptor, 0o600)
        with os.fdopen(descriptor, "w", encoding="utf-8") as stream:
            stream.write(payload)
            stream.write("\n")
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_name, target)
    except BaseException:
        with suppress(OSError):
            os.close(descriptor)
        with suppress(OSError):
            os.unlink(temporary_name)
        raise


@supervisor_app.command("snapshot")
def snapshot_command(
    database: Annotated[Path, typer.Option("--db", help="Execution SQLite database to inspect")],
    mode: Annotated[str, typer.Option("--mode", help="Explicit scope: paper or live")],
    output: Annotated[
        Path | None, typer.Option("--output", help="Private JSON output path")
    ] = None,
    project_root: Annotated[
        Path | None, typer.Option("--project-root", help="Root containing allowlisted specs")
    ] = None,
    max_age_seconds: Annotated[
        int, typer.Option("--max-age-seconds", min=1, help="Maximum accepted source age")
    ] = 300,
) -> None:
    """Print or write a sanitized snapshot; never opens a broker or mutates TAI state."""
    from tradingagents.supervisor.snapshot import build_snapshot

    try:
        snapshot = build_snapshot(
            database,
            mode=mode.strip().lower(),
            max_age_seconds=max_age_seconds,
            project_root=project_root,
        )
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from None

    payload = snapshot.model_dump_json(indent=2)
    if output is None:
        typer.echo(payload)
        return
    try:
        _write_private_snapshot(output, payload)
    except (OSError, ValueError):
        raise typer.BadParameter("could not write snapshot to the selected path") from None


@supervisor_app.command("serve")
def serve_command(
    snapshot: Annotated[Path, typer.Option("--snapshot", help="Validated fixed snapshot path")],
) -> None:
    """Serve only get_tai_status over stdio for a configured MCP client."""
    from tradingagents.supervisor.mcp_server import serve_snapshot

    try:
        serve_snapshot(snapshot)
    except RuntimeError:
        raise typer.BadParameter("install the optional tradingagents[supervisor] extra") from None
    except ValueError:
        raise typer.BadParameter("snapshot is invalid or outside the accepted schema") from None


@supervisor_app.command("budget")
def budget_command(
    config: Annotated[Path, typer.Option("--config", help="Private supervisor policy YAML")],
) -> None:
    """Show separate supervisor call, cost, and token accounting for the UTC day."""
    from tradingagents.supervisor.config import load_runtime_config
    from tradingagents.supervisor.store import SupervisorStore

    try:
        runtime = load_runtime_config(config)
        summary = SupervisorStore(runtime.supervisor_db).summary()
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from None
    typer.echo(json.dumps(summary, sort_keys=True, default=str))


@supervisor_app.command("run")
def run_command(
    config: Annotated[Path, typer.Option("--config", help="Private supervisor policy YAML")],
    task_id: Annotated[str, typer.Option("--task", help="Configured scheduled task identity")],
) -> None:
    """Claim one due task, refresh its snapshot, run once, and settle its bounded result."""
    from tradingagents.supervisor.config import load_runtime_config
    from tradingagents.supervisor.delivery import LocalDelivery
    from tradingagents.supervisor.memory import attach_memory_context
    from tradingagents.supervisor.runner import HermesRunner, RunnerConfig
    from tradingagents.supervisor.snapshot import build_snapshot
    from tradingagents.supervisor.store import (
        BudgetAdmissionError,
        SupervisorStore,
    )

    try:
        runtime = load_runtime_config(config)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from None
    if task_id != runtime.task.task_id:
        raise typer.BadParameter("task_id_not_configured")
    if runtime.mode != "paper":
        typer.echo(json.dumps({"status": "paper_mode_required"}, sort_keys=True))
        raise typer.Exit(code=3)
    if not runtime.task.enabled:
        typer.echo(json.dumps({"status": "disabled", "task_id": task_id}, sort_keys=True))
        return
    if runtime.budget.provider_hard_cap_confirmed is not True:
        typer.echo(json.dumps({"status": "provider_hard_cap_required"}, sort_keys=True))
        raise typer.Exit(code=3)

    store = SupervisorStore(runtime.supervisor_db)
    try:
        store.register_task(runtime.task)
        claim = store.claim_due_task(task_id)
    except ValueError as exc:
        raise typer.BadParameter(str(exc)) from None
    if claim is None:
        typer.echo(json.dumps({"status": "not_due", "task_id": task_id}, sort_keys=True))
        return

    try:
        snapshot = build_snapshot(
            runtime.execution_db,
            mode=runtime.mode,
            project_root=runtime.project_root,
        )
        snapshot_source = next(
            source for source in snapshot.sources if source.name == "execution_store"
        )
        current = (
            snapshot.account_scope == "bound"
            and snapshot.audit_integrity == "valid"
            and snapshot.watch_summary is not None
            and snapshot_source.freshness == "fresh"
        )
        if not current:
            store.finish_task_attempt(claim.attempt_id, "skipped")
            typer.echo(json.dumps({"status": "snapshot_not_current", "task_id": task_id}))
            return
        remembered = store.read_approved_memory(
            mode=runtime.mode,
            account_ref=snapshot.account_ref,
        )
        snapshot = attach_memory_context(snapshot, remembered)
        _write_private_snapshot(runtime.snapshot_path, snapshot.model_dump_json())
    except (OSError, ValueError, StopIteration):
        store.finish_task_attempt(claim.attempt_id, "failed")
        typer.echo(json.dumps({"status": "snapshot_unavailable", "task_id": task_id}))
        raise typer.Exit(code=1) from None

    runner = HermesRunner(
        store,
        RunnerConfig(
            compose_file=runtime.compose_file,
            snapshot_path=runtime.snapshot_path,
            hermes_config=runtime.hermes_config,
            profile_home=runtime.profile_home,
            run_root=runtime.run_root,
            image=runtime.image,
            mode=runtime.mode,
        ),
    )
    try:
        result = runner.run_once(task_id, runtime.budget)
    except BudgetAdmissionError as exc:
        store.finish_task_attempt(claim.attempt_id, "skipped")
        typer.echo(json.dumps({"status": str(exc), "task_id": task_id}, sort_keys=True))
        raise typer.Exit(code=3) from None
    except ValueError as exc:
        store.finish_task_attempt(claim.attempt_id, "failed")
        typer.echo(json.dumps({"status": str(exc), "task_id": task_id}, sort_keys=True))
        raise typer.Exit(code=2) from None

    attempt_outcome = (
        "completed"
        if result.status == "completed"
        else "unknown"
        if result.status in {"unknown", "delivery_uncertain", "cleanup_failed"}
        else "failed"
    )
    store.finish_task_attempt(
        claim.attempt_id,
        attempt_outcome,
        result_digest=(
            hashlib.sha256(result.output.encode("utf-8")).hexdigest() if result.output else None
        ),
    )
    delivery_status = "not_configured"
    if runtime.task.destination_ref is not None:
        event_ref = hashlib.sha256(claim.occurrence_id.encode("ascii")).hexdigest()[:32]
        report = result.output[:4000] or json.dumps(
            {
                "status": result.status,
                "returncode": result.returncode,
                "timed_out": result.timed_out,
            },
            sort_keys=True,
        )
        try:
            delivery = LocalDelivery(store, runtime.local_destinations)
            receipt = delivery.deliver(
                event_ref,
                runtime.task.destination_ref,
                report,
            )
            delivery_status = receipt.status
        except (OSError, ValueError):
            delivery_status = "blocked"
    typer.echo(
        json.dumps(
            {
                "task_id": task_id,
                "run_id": result.run_id,
                "status": result.status,
                "returncode": result.returncode,
                "timed_out": result.timed_out,
                "delivery_status": delivery_status,
                "output": result.output,
            },
            sort_keys=True,
        )
    )
