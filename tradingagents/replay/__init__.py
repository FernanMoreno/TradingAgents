"""Replay recorded agent decisions through the unchanged production gate.

Lives outside ``tradingagents.simulation`` on purpose: the simulation core must
not import production execution, while this package bridges the two.
"""

from tradingagents.replay.run import run_replay

__all__ = ["run_replay"]
