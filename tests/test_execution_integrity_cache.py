"""Concurrent cache writers must own distinct temporary files."""
import json
from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest

from tradingagents.dataflows import daily_cache, sec_edgar


@pytest.mark.parametrize("kind", ["daily", "edgar"])
def test_concurrent_writers_have_independent_temporaries(tmp_path, monkeypatch, kind):
    barrier = Barrier(2)
    replace = daily_cache.os.replace
    sources = []

    def synchronized_replace(source, target):
        sources.append(str(source))
        barrier.wait(timeout=5)
        return replace(source, target)

    monkeypatch.setattr(daily_cache.os, "replace", synchronized_replace)
    if kind == "daily":
        path = tmp_path / "cache.json"
        def write():
            return daily_cache._write(path, json.dumps({"valid": True}))
    else:
        monkeypatch.setattr(sec_edgar, "get_config", lambda: {"data_cache_dir": str(tmp_path)})
        monkeypatch.setattr(sec_edgar, "_fetch_json", lambda url: {"valid": True})
        path = tmp_path / "sec_edgar" / "cache.json"
        def write():
            return sec_edgar._cached_json_uncached("unused", "cache.json")
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(write) for _ in range(2)]
        errors = [future.exception() for future in futures]
    assert len(set(sources)) == 2
    assert errors == [None, None]
    assert json.loads(path.read_text()) == {"valid": True}
    assert list(path.parent.iterdir()) == [path]
