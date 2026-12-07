"""Offline simulation CLI; network access is limited to the explicit fetch command."""

from __future__ import annotations

import json
from pathlib import Path

import typer

from cli.simulation_data import fetch_history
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
        typer.echo(f"{symbol}: {path}")


if __name__ == "__main__":
    sim_app()
