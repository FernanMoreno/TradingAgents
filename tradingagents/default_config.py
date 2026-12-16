"""Compatibility alias for provider and benchmark defaults.

Model, graph, debate, checkpoint, and reflection settings were retired. New
runtime configuration belongs to ``ExecutionConfig`` or ``dataflows.defaults``.
"""

from __future__ import annotations

import os

from tradingagents.dataflows.defaults import DATAFLOW_DEFAULTS

DEFAULT_CONFIG = {
    **DATAFLOW_DEFAULTS,
    "benchmark_ticker": os.environ.get("TRADINGAGENTS_BENCHMARK_TICKER") or None,
    "benchmark_map": {
        ".NS": "^NSEI",
        ".BO": "^BSESN",
        ".T": "^N225",
        ".HK": "^HSI",
        ".L": "^FTSE",
        ".TO": "^GSPTSE",
        ".AX": "^AXJO",
        ".SS": "000001.SS",
        ".SZ": "399001.SZ",
        ".SA": "^BVSP",
        "": "SPY",
    },
}
