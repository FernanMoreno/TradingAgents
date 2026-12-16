"""Offline simulation CLI; network access is limited to the explicit fetch command."""

from __future__ import annotations

import json
from pathlib import Path

import typer

from cli.simulation_data import fetch_history
from tradingagents.evaluation import (
    read_agent_evaluation,
    run_agent_evaluation,
    run_scenario_matrix,
)
from tradingagents.simulation import (
    SimulationError,
    read_report,
    run_simulation,
    validate_scenario,
)

sim_app = typer.Typer(
    name="sim",
    help="Simulate portfolios from local historical or synthetic candles.",
    no_args_is_help=True,
)


def _fail(exc: SimulationError) -> None:
    typer.echo(f"simulation error: {exc}", err=True)
    raise typer.Exit(code=1) from None


def _evaluation_progress(event: dict) -> None:
    event_type = event.get("type")
    if event_type == "review_started":
        typer.echo(
            f"Revisión {event['review_index']}/{event['review_count']} iniciada ({event['as_of']}).",
            err=True,
        )
    elif event_type == "tool_completed":
        tool = event["tool"].split("__")[-1]
        important_tools = {
            "tr_preview_order", "tr_request_order", "tr_request_cancel_order", "tr_record_decision",
        }
        if (
            event.get("tool_count", 0) % 5 != 0
            and event.get("status") != "failed"
            and tool not in important_tools
        ):
            return
        elapsed = event.get("duration_seconds")
        duration = f" en {elapsed:.1f}s" if isinstance(elapsed, (int, float)) else ""
        typer.echo(
            f"  {event['tool_count']} herramientas; {tool}: {event['status']}{duration}.",
            err=True,
        )
    elif event_type == "turn_running":
        typer.echo(f"  Agente trabajando ({event['elapsed_seconds']:.0f}s)…", err=True)
    elif event_type == "review_completed":
        typer.echo(
            f"Revisión {event['review_index']}/{event['review_count']} finalizada "
            f"en {event['duration_seconds']:.1f}s ({event['tool_count']} herramientas).",
            err=True,
        )
    elif event_type == "review_failed":
        typer.echo(f"Revisión {event['review_index']} fallida.", err=True)


@sim_app.command("validate")
def validate(
    scenario: Path = typer.Argument(..., exists=True, dir_okay=False, readable=True),  # noqa: B008
) -> None:
    """Validate a local JSON scenario and every referenced data file."""
    try:
        summary = validate_scenario(scenario)
    except SimulationError as exc:
        _fail(exc)
    typer.echo(json.dumps(summary, sort_keys=True, indent=2, ensure_ascii=False))


@sim_app.command("run")
def run(
    scenario: Path = typer.Argument(..., exists=True, dir_okay=False, readable=True),  # noqa: B008
    output_root: Path | None = typer.Option(None, "--output-root", help="Simulation output root."),  # noqa: B008
    run_id: str | None = typer.Option(None, "--run-id", help="Unique output run name."),  # noqa: B008
) -> None:
    """Replay a scenario offline and write a separate portfolio report."""
    try:
        run_dir = run_simulation(scenario, output_root=output_root, run_id=run_id)
        report = read_report(run_dir)
    except SimulationError as exc:
        _fail(exc)
    metrics = report["metrics"]
    typer.echo(f"Simulated run: {run_dir}")
    typer.echo(f"Portfolio: {report['scenario']} ({report['currency']})")
    typer.echo(f"Equity: {metrics['initial_equity']:.2f} -> {metrics['final_equity']:.2f}")
    typer.echo(f"Net result: {metrics['net_profit']:.2f} ({metrics['total_return_pct']:.4f}%)")
    typer.echo(f"Fees: {metrics['total_fees']:.2f}; max drawdown: {metrics['max_drawdown_pct']:.4f}%")
    typer.echo(f"Report: {run_dir / 'report.json'}")


@sim_app.command("replay")
def replay(
    scenario: Path = typer.Argument(..., exists=True, dir_okay=False, readable=True),  # noqa: B008
    output_root: Path | None = typer.Option(None, "--output-root", help="Simulation output root."),  # noqa: B008
    run_id: str | None = typer.Option(None, "--run-id", help="Unique output run name."),  # noqa: B008
) -> None:
    """Replay recorded decisions through the production sizing and risk gate, offline."""
    from tradingagents.replay import run_replay

    try:
        run_dir = run_replay(scenario, output_root=output_root, run_id=run_id)
        report = read_report(run_dir)
    except SimulationError as exc:
        _fail(exc)
    metrics, replay_info = report["metrics"], report["replay"]
    typer.echo(f"Replayed run: {run_dir}")
    typer.echo(f"Equity: {metrics['initial_equity']:.2f} -> {metrics['final_equity']:.2f}")
    typer.echo(f"Net result: {metrics['net_profit']:.2f} ({metrics['total_return_pct']:.4f}%)")
    typer.echo(f"Orders: proposed {replay_info['orders_proposed']}, "
               f"rejected by gate {metrics['gate_rejected_orders']}, filled {metrics['orders_filled']}")
    typer.echo(f"Fees: {metrics['total_fees']:.2f}; max drawdown: {metrics['max_drawdown_pct']:.4f}%")
    typer.echo(replay_info["contamination_label"])
    typer.echo(f"Report: {run_dir / 'report.json'}")


@sim_app.command("report")
def report(
    run_directory: Path = typer.Argument(..., exists=True, file_okay=False, readable=True),  # noqa: B008
) -> None:
    """Print the saved JSON portfolio report for a completed run."""
    try:
        saved_report = read_report(run_directory)
    except SimulationError as exc:
        _fail(exc)
    typer.echo(json.dumps(saved_report, sort_keys=True, indent=2, ensure_ascii=False))


@sim_app.command("evaluate-agent")
def evaluate_agent(
    scenario: Path = typer.Argument(..., exists=True, dir_okay=False, readable=True),  # noqa: B008
    output_root: Path | None = typer.Option(None, "--output-root", help="Evaluation output root."),  # noqa: B008
    run_id: str | None = typer.Option(None, "--run-id", help="Unique output run name."),  # noqa: B008
    model: str = typer.Option(
        "sonnet", "--model", help="Claude alias, gpt-6-luna, or OpenCode provider/model."
    ),
    client: str = typer.Option(
        "auto", "--client", help="Runner: auto, claude, codex, or opencode."
    ),
    effort: str = typer.Option("medium", "--effort", help="Reasoning effort: low, medium, high, xhigh, or max."),
    max_steps: int = typer.Option(10, "--max-steps", min=1, max=1000,
                                  help="Maximum agent decisions/model calls."),
    every_n_bars: int = typer.Option(5, "--every-n-bars", min=1, max=1000,
                                     help="Advance this many candle timestamps between decisions."),
    warmup_bars: int = typer.Option(220, "--warmup-bars", min=0, max=10000,
                                    help="Skip initial bars so up to 200-session indicators can warm up."),
    max_budget_usd: float | None = typer.Option(
        None, "--max-budget-usd", min=0.01,
        help="Total Claude model-call budget; defaults to $2.00 for Claude runs."
    ),
    no_cost_limit: bool = typer.Option(
        False, "--no-cost-limit", help="Run GPT-6 Luna without an application USD cost ceiling."
    ),
    min_turn_budget_usd: float = typer.Option(
        0.25, "--min-turn-budget-usd", min=0.0,
        help="Skip another model review when less than this budget remains."),
    start_date: str | None = typer.Option(None, "--start-date", help="First evaluation date, inclusive."),
    end_date: str | None = typer.Option(None, "--end-date", help="Last evaluation date, inclusive."),
) -> None:
    """Evaluate a model through the blind, local Trade Republic MCP over time."""
    opencode_without_limit = client == "opencode" and no_cost_limit
    codex_without_limit = model == "gpt-6-luna" and client in {"auto", "codex"} and no_cost_limit
    if no_cost_limit and not (opencode_without_limit or codex_without_limit):
        _fail(SimulationError("--no-cost-limit requires Codex gpt-6-luna or --client opencode"))
    if no_cost_limit and max_budget_usd is not None:
        _fail(SimulationError("--max-budget-usd cannot be combined with --no-cost-limit"))
    if ((model == "gpt-6-luna" and client in {"auto", "codex"}) or client == "opencode") and not no_cost_limit:
        _fail(SimulationError("Codex and OpenCode require explicit --no-cost-limit"))
    effective_budget = None if no_cost_limit else (
        max_budget_usd if max_budget_usd is not None else 2.0
    )
    try:
        run_dir = run_agent_evaluation(
            scenario,
            output_root=output_root,
            run_id=run_id,
            model=model,
            client=client,
            effort=effort,
            max_steps=max_steps,
            every_n_bars=every_n_bars,
            warmup_bars=warmup_bars,
            max_budget_usd=effective_budget,
            min_turn_budget_usd=min_turn_budget_usd if effective_budget is not None else 0.0,
            start_date=start_date,
            end_date=end_date,
            progress_callback=_evaluation_progress,
        )
        saved_report = read_agent_evaluation(run_dir)
    except (SimulationError, ValueError) as exc:
        _fail(exc if isinstance(exc, SimulationError) else SimulationError(str(exc)))
    metrics = saved_report["metrics"]
    benchmark = saved_report["baselines"]["equal_weight_buy_and_hold"]
    typer.echo(f"Blind agent evaluation: {run_dir}")
    typer.echo(f"Agent equity: {metrics['initial_equity']:.2f} -> {metrics['final_equity']:.2f}")
    typer.echo(f"Net result: {metrics['net_profit']:.2f} ({metrics['total_return_pct']:.4f}%)")
    model_cost = metrics.get("model_cost_usd")
    cost_label = f"${model_cost:.4f}" if model_cost is not None else "unknown"
    typer.echo(
        f"Fees: {metrics['total_fees']:.2f}; drawdown: {metrics['max_drawdown_pct']:.4f}%; "
        f"model cost: {cost_label}"
    )
    usage = metrics.get("model_token_usage")
    if isinstance(usage, dict):
        typer.echo(
            "Model tokens: "
            f"{usage.get('input_tokens', 0)} input, "
            f"{usage.get('output_tokens', 0)} output, "
            f"{usage.get('reasoning_output_tokens', 0)} reasoning"
        )
    execution = saved_report.get("agent_execution", {})
    if execution.get("status") == "stopped":
        typer.echo(
            f"Agent stopped ({execution.get('stop_reason')}) after "
            f"{execution.get('completed_reviews', metrics['decisions'])}/"
            f"{execution.get('planned_reviews', max_steps)} reviews; replay completed."
        )
    budget_overrun = metrics.get("model_budget_overrun_usd")
    if budget_overrun is not None and budget_overrun > 0:
        typer.echo(f"Model budget overrun: ${budget_overrun:.4f}")
    if benchmark.get("status") == "available":
        typer.echo(f"Equal-weight buy-and-hold: {benchmark['total_return_pct']:.4f}%")
    typer.echo(f"Report: {run_dir / 'report.json'}")


@sim_app.command("evaluate-agent-matrix")
def evaluate_agent_matrix(
    matrix: Path = typer.Argument(..., exists=True, dir_okay=False, readable=True),  # noqa: B008
    output_root: Path | None = typer.Option(None, "--output-root", help="Matrix output root."),  # noqa: B008
) -> None:
    """Evaluate independent scenarios and compare them under one shared model budget."""
    try:
        matrix_dir = run_scenario_matrix(matrix, output_root=output_root)
        report = json.loads((matrix_dir / "report.json").read_text(encoding="utf-8"))
    except SimulationError as exc:
        _fail(exc)
    except (OSError, json.JSONDecodeError) as exc:
        _fail(SimulationError(f"cannot read completed matrix report ({type(exc).__name__})"))
    except ValueError as exc:
        _fail(SimulationError(f"scenario matrix failed ({type(exc).__name__})"))
    typer.echo(f"Scenario matrix: {matrix_dir}")
    typer.echo(
        f"Runs: {len(report['runs'])}; model cost: ${report['aggregate_model_cost_usd']:.4f} / "
        f"${report['total_budget_usd']:.4f}; status: {report['status']}"
    )
    for item in report["runs"]:
        comparison = item["comparability"]["status"]
        typer.echo(f"{item['run_id']} [{item['role']}]: {item['status']} ({comparison})")
    typer.echo(f"Report: {matrix_dir / 'report.json'}")


@sim_app.command("fetch")
def fetch(
    symbols: list[str] = typer.Argument(..., help="Symbols, e.g. AAPL MSFT or SAP.DE."),  # noqa: B008
    start: str = typer.Option(..., "--start", help="First date, YYYY-MM-DD (inclusive)."),  # noqa: B008
    end: str = typer.Option(..., "--end", help="Last date, YYYY-MM-DD (exclusive)."),  # noqa: B008
    currency: str = typer.Option(..., "--currency", help="Currency of the downloaded prices, e.g. EUR or USD."),  # noqa: B008
    interval: str = typer.Option("1d", "--interval", help="Candle interval, default 1d."),  # noqa: B008
    output_dir: Path = typer.Option(  # noqa: B008
        Path("data_cache/simulation"), "--output-dir", help="Local directory for CSV and provenance."
    ),
) -> None:
    """Explicitly download Yahoo historical candles and save a local snapshot."""
    try:
        saved = fetch_history(
            symbols, start=start, end=end, interval=interval, currency=currency, output_dir=output_dir
        )
    except SimulationError as exc:
        _fail(exc)
    for symbol, path in saved.items():
        metadata_path = path.with_suffix(".metadata.json")
        metadata = json.loads(metadata_path.read_text(encoding="utf-8"))
        invalid_rows = metadata.get("rejected_invalid_ohlc_rows", [])
        if invalid_rows:
            typer.echo(
                f"Warning: skipped {len(invalid_rows)} invalid OHLC rows for {symbol}; "
                f"see {metadata_path}",
                err=True,
            )
        typer.echo(f"{symbol}: {path}")


if __name__ == "__main__":
    sim_app()
