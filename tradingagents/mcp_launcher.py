"""Drop client credentials before importing and starting an MCP server module."""

from __future__ import annotations

import os
import sys

_ALLOWED_ENV = frozenset({
    "HOME", "USERPROFILE", "PATH", "LANG", "LC_ALL", "SYSTEMROOT", "WINDIR",
    "TMP", "TEMP", "TMPDIR", "PYTHONPATH", "TRADINGAGENTS_EXEC_HOME",
    "TRADINGAGENTS_TR_SESSION_STORE", "TRADINGAGENTS_TR_SESSION_FILE",
    "TRADINGAGENTS_TR_PHONE",
    "TRADINGAGENTS_TR_EXCHANGE", "TRADINGAGENTS_MCP_TIER",
    "TRADINGAGENTS_MCP_CLIENT",
})


def sanitized_environment(source: dict[str, str] | None = None) -> dict[str, str]:
    environment = os.environ if source is None else source
    return {key: value for key, value in environment.items() if key in _ALLOWED_ENV}


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or any(not item or item.startswith("-") for item in args[:1]):
        raise SystemExit("expected an MCP server module name")
    module, server_args = args[0], args[1:]
    if module not in {
        "tradingagents.traderepublic_mcp_server",
        "tradingagents.traderepublic_sim_mcp_server",
        "tradingagents.traderepublic_shadow_mcp_server",
    }:
        raise SystemExit("MCP launcher module is not allowlisted")
    environment = sanitized_environment()
    os.execve(sys.executable, [sys.executable, "-m", module, *server_args], environment)
    return 127


if __name__ == "__main__":
    raise SystemExit(main())
