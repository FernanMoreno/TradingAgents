"""Load the reviewed MCP server and tool contract used by client adapters."""

from __future__ import annotations

import json
from functools import lru_cache
from importlib.resources import files


@lru_cache(maxsize=1)
def load_operator_manifest() -> dict:
    raw = files("tradingagents.resources").joinpath("tr-operator-manifest.json").read_text(
        encoding="utf-8"
    )
    manifest = json.loads(raw)
    if (manifest.get("version") != 1 or not isinstance(manifest.get("servers"), dict)
            or not isinstance(manifest.get("tools"), list)
            or not isinstance(manifest.get("tiers"), dict)
            or not isinstance(manifest.get("result_schema_versions"), dict)):
        raise ValueError("Trade Republic operator manifest is invalid")
    tools = manifest["tools"]
    if len(tools) != len(set(tools)) or not all(isinstance(name, str) for name in tools):
        raise ValueError("Trade Republic operator tool manifest is invalid")
    if set(manifest["tiers"]) != {"analyze", "stage", "live_auto_bounded"}:
        raise ValueError("Trade Republic operator tiers are invalid")
    versions = manifest["result_schema_versions"]
    if any(name not in tools or type(version) is not int or version < 1
           for name, version in versions.items()):
        raise ValueError("Trade Republic result schema versions are invalid")
    if versions != {
        "tr_research_news": 2, "tr_research_bundle": 2, "tr_decision_context": 2,
    }:
        raise ValueError("Trade Republic result schema versions are unsupported")
    if any(not set(names) <= set(tools) for names in manifest["tiers"].values()):
        raise ValueError("Trade Republic operator tier references an unknown tool")
    return manifest
