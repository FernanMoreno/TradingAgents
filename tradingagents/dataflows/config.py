from contextlib import contextmanager
from contextvars import ContextVar
from copy import deepcopy

from tradingagents.dataflows.defaults import DATAFLOW_DEFAULTS

# Provider defaults may be overridden by one caller or one scoped data request.
_config: dict | None = None

# A caller-scoped config keeps concurrent data requests isolated.
_run_config: ContextVar[dict | None] = ContextVar("tradingagents_run_config", default=None)


def initialize_config():
    """Initialize the configuration with default values."""
    global _config
    if _config is None:
        _config = deepcopy(DATAFLOW_DEFAULTS)


def _merge(base: dict, config: dict) -> dict:
    """Merge ``config`` into ``base``: dict-valued keys one level deep, scalars replaced."""
    for key, value in deepcopy(config).items():
        if isinstance(value, dict) and isinstance(base.get(key), dict):
            base[key].update(value)
        else:
            base[key] = value
    return base


def set_config(config: dict):
    """Update the configuration with custom values.

    Dict-valued keys (e.g. ``data_vendors``) are merged one level deep so a
    partial update like ``{"data_vendors": {"core_stock_apis": "alpha_vantage"}}``
    keeps the other nested keys from the default; scalar keys are replaced.
    """
    initialize_config()
    _merge(_config, config)


@contextmanager
def run_config(config: dict):
    """Serve ``config``, over the defaults, to every read made inside the block."""
    token = _run_config.set(_merge(deepcopy(DATAFLOW_DEFAULTS), config))
    try:
        yield
    finally:
        _run_config.reset(token)


def get_config() -> dict:
    """Get the configuration of the run in progress, else the process-wide one."""
    scoped = _run_config.get()
    if scoped is not None:
        return deepcopy(scoped)
    if _config is None:
        initialize_config()
    return deepcopy(_config)


# Initialize with default config
initialize_config()
