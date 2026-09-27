"""Per-type expiry of the fundamentals cache (spec 016 revision)."""

import time

import pytest

from tradingagents.dataflows import daily_cache, y_finance
from tradingagents.dataflows.config import run_config


@pytest.fixture()
def clock(tmp_path, monkeypatch):
    monkeypatch.setattr(daily_cache, "get_config",
                        lambda: {"data_cache_dir": str(tmp_path), "fundamentals_cache": True})
    now = [time.time()]
    monkeypatch.setattr(daily_cache, "_now", lambda: now[0])
    return now


@pytest.mark.unit
def test_entry_is_served_within_its_ttl_and_refetched_after(clock):
    calls = []
    compute = lambda: calls.append(1) or {"a": 1, "b": 2}  # noqa: E731
    daily_cache.cached_json("ns", ("X",), compute, ttl=900)
    clock[0] += 899
    daily_cache.cached_json("ns", ("X",), compute, ttl=900)
    assert len(calls) == 1
    clock[0] += 2
    daily_cache.cached_json("ns", ("X",), compute, ttl=900)
    assert len(calls) == 2


@pytest.mark.unit
def test_each_data_type_uses_its_own_ttl():
    assert y_finance.PROFILE_TTL == 15 * 60
    assert y_finance.INSIDERS_TTL == 60 * 60
    assert y_finance.STATEMENTS_TTL == 24 * 60 * 60


@pytest.mark.unit
def test_off_switch_bypasses_the_cache(tmp_path, monkeypatch):
    monkeypatch.setattr(daily_cache, "get_config",
                        lambda: {"data_cache_dir": str(tmp_path), "fundamentals_cache": False})
    calls = []
    for _ in range(2):
        daily_cache.cached_json("ns", ("X",), lambda: calls.append(1) or {"a": 1, "b": 2}, ttl=900)
    assert len(calls) == 2 and not (tmp_path / "ns").exists()


@pytest.mark.unit
def test_off_switch_env_var(monkeypatch):
    import importlib

    from tradingagents import default_config

    assert default_config.DEFAULT_CONFIG["fundamentals_cache"] is True
    monkeypatch.setenv("TRADINGAGENTS_FUNDAMENTALS_CACHE", "off")
    try:
        assert importlib.reload(default_config).DEFAULT_CONFIG["fundamentals_cache"] is False
    finally:
        monkeypatch.delenv("TRADINGAGENTS_FUNDAMENTALS_CACHE")
        importlib.reload(default_config)


@pytest.mark.unit
def test_off_switch_through_run_config(tmp_path):
    calls = []
    with run_config({"data_cache_dir": str(tmp_path), "fundamentals_cache": False}):
        for _ in range(2):
            daily_cache.cached_json("ns", ("X",), lambda: calls.append(1) or {"a": 1, "b": 2}, ttl=900)
    assert len(calls) == 2
