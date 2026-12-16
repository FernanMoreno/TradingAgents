"""Run a ``decision_log`` scenario through the production gate."""

from __future__ import annotations

from pathlib import Path

from tradingagents.replay.adapter import make_decider
from tradingagents.simulation import SimulationError, load_scenario, run_simulation


def run_replay(scenario_path: str | Path, *, output_root: str | Path | None = None,
               run_id: str | None = None, sizer=None) -> Path:
    """Replay recorded decisions with the production intent builder and risk gate.

    ``sizer(context) -> target shares`` is optional and can only shrink a Buy order.
    """
    scenario = load_scenario(scenario_path)
    if scenario.strategy["type"] != "decision_log":
        raise SimulationError("replay needs strategy.type=decision_log; use sim run for other strategies")
    decider, workdir = make_decider(scenario, sizer)
    try:
        return run_simulation(scenario_path, output_root=output_root, run_id=run_id, decider=decider)
    finally:
        workdir.cleanup()
