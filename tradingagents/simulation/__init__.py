"""Offline portfolio simulation APIs.

This package does not import network dataflows, broker adapters, credentials,
or the production execution store. Network downloads are explicit in
``fetch_history`` and are never called during a replay.
"""

from tradingagents.simulation.engine import read_report, run_simulation
from tradingagents.simulation.scenario import SimulationError, load_scenario, validate_scenario

__all__ = [
    "SimulationError",
    "load_scenario",
    "read_report",
    "run_simulation",
    "validate_scenario",
]
