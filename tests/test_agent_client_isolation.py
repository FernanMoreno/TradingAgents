import json
import os
import subprocess
import sys
from pathlib import Path


def test_package_import_does_not_load_dotenv_or_model_packages(tmp_path):
    (tmp_path / ".env").write_text(
        "TRADINGAGENTS_LLM_PROVIDER=dotenv-sentinel\nOPENAI_API_KEY=dotenv-secret\n",
        encoding="utf-8",
    )
    (tmp_path / ".env.enterprise").write_text(
        "ANTHROPIC_API_KEY=enterprise-secret\n", encoding="utf-8",
    )
    root = os.fspath(Path(__file__).resolve().parents[1])
    environment = {"PATH": os.environ.get("PATH", ""), "PYTHONPATH": root}
    result = subprocess.run(
        [
            sys.executable,
            "-c",
            "import json, os, sys, tradingagents; "
            "print(json.dumps({'provider': os.getenv('TRADINGAGENTS_LLM_PROVIDER'), "
            "'loaded': sorted(name for name in sys.modules if name.startswith(('langchain', 'langgraph', 'dotenv')))}))",
        ],
        cwd=tmp_path,
        env=environment,
        check=True,
        capture_output=True,
        text=True,
    )
    state = json.loads(result.stdout)
    assert state == {"provider": None, "loaded": []}


def test_operational_cli_help_imports_without_graph_or_model_dependencies():
    root = os.fspath(__import__("pathlib").Path(__file__).resolve().parents[1])
    code = """
import importlib.abc
import sys

blocked = ('tradingagents.graph', 'tradingagents.agents', 'tradingagents.llm_clients', 'langchain', 'langgraph')

class Block(importlib.abc.MetaPathFinder):
    def find_spec(self, fullname, path=None, target=None):
        if any(fullname == item or fullname.startswith(item + '.') for item in blocked):
            raise AssertionError('blocked import: ' + fullname)

sys.meta_path.insert(0, Block())
from typer.testing import CliRunner
from cli.operator_main import app
result = CliRunner().invoke(app, ['--help'])
if result.exit_code:
    raise SystemExit(result.output or result.exception)
"""
    result = subprocess.run(
        [sys.executable, "-c", code],
        cwd=root,
        env={"PATH": os.environ.get("PATH", ""), "PYTHONPATH": root},
        check=True,
        capture_output=True,
        text=True,
    )
    assert result.stderr == ""


def test_mcp_child_allowlist_keeps_broker_session_names_and_drops_client_auth():
    from tradingagents.mcp_launcher import sanitized_environment

    result = sanitized_environment({
        "PATH": "/bin",
        "HOME": "/tmp/operator",
        "TRADINGAGENTS_TR_PHONE": "+10000000000",
        "TRADINGAGENTS_TR_SESSION_STORE": "keyring",
        "TRADINGAGENTS_TR_SESSION_FILE": "/private/tr-session.json",
        "TRADINGAGENTS_MCP_TIER": "stage",
        "ANTHROPIC_API_KEY": "client-secret",
        "OPENAI_API_KEY": "client-secret",
        "DOTENV_SENTINEL": "dotenv-secret",
    })
    assert result == {
        "PATH": "/bin",
        "HOME": "/tmp/operator",
        "TRADINGAGENTS_TR_PHONE": "+10000000000",
        "TRADINGAGENTS_TR_SESSION_STORE": "keyring",
        "TRADINGAGENTS_TR_SESSION_FILE": "/private/tr-session.json",
        "TRADINGAGENTS_MCP_TIER": "stage",
    }
