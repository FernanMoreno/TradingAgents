"""Execution configuration: hard limits have no defaults and bad config disables trading."""

import pytest

from tradingagents.execution.config import (
    ExecutionConfig,
    ExecutionDisabled,
    load_execution_config,
)

VALID = """
limits:
  allocated_capital: 10000
  max_position_pct: 10
  max_concentration_pct: 25
  max_daily_loss_pct: 2
  max_orders_per_day: 5
  price_band_pct: 1
  max_consecutive_failures: 3
universe: [aapl, MSFT]
sizing_mode: table
rating_weights: {Buy: 1.0, Overweight: 0.5, Underweight: 0.5}
"""


def _write(tmp_path, text):
    path = tmp_path / "execution.yaml"
    path.write_text(text, encoding="utf-8")
    return path


@pytest.mark.unit
def test_valid_config_loads_and_normalizes_universe(tmp_path):
    cfg = load_execution_config(_write(tmp_path, VALID))
    assert isinstance(cfg, ExecutionConfig)
    assert cfg.universe == ["AAPL", "MSFT"]
    assert cfg.limits.max_orders_per_day == 5


@pytest.mark.unit
def test_missing_file_disables_execution(tmp_path):
    with pytest.raises(ExecutionDisabled):
        load_execution_config(tmp_path / "absent.yaml")


@pytest.mark.unit
@pytest.mark.parametrize("field", [
    "allocated_capital", "max_position_pct", "max_concentration_pct",
    "max_daily_loss_pct", "max_orders_per_day", "price_band_pct",
    "max_consecutive_failures",
])
def test_every_hard_limit_is_required(tmp_path, field):
    text = "\n".join(line for line in VALID.splitlines() if f"{field}:" not in line)
    with pytest.raises(ExecutionDisabled):
        load_execution_config(_write(tmp_path, text))


@pytest.mark.unit
@pytest.mark.parametrize("bad", [
    "max_position_pct: 0", "max_position_pct: 150", "allocated_capital: -1",
    "max_orders_per_day: 0",
])
def test_out_of_range_limits_disable_execution(tmp_path, bad):
    key = bad.split(":")[0]
    text = "\n".join(
        f"  {bad}" if line.strip().startswith(f"{key}:") else line for line in VALID.splitlines()
    )
    with pytest.raises(ExecutionDisabled):
        load_execution_config(_write(tmp_path, text))


@pytest.mark.unit
def test_unknown_keys_are_rejected(tmp_path):
    with pytest.raises(ExecutionDisabled):
        load_execution_config(_write(tmp_path, VALID + "leverage: 5\n"))


@pytest.mark.unit
def test_empty_universe_disables_execution(tmp_path):
    with pytest.raises(ExecutionDisabled):
        load_execution_config(_write(tmp_path, VALID.replace("[aapl, MSFT]", "[]")))


@pytest.mark.unit
def test_rating_weight_outside_unit_interval_is_rejected(tmp_path):
    with pytest.raises(ExecutionDisabled):
        load_execution_config(_write(tmp_path, VALID.replace("Buy: 1.0", "Buy: 1.5")))
