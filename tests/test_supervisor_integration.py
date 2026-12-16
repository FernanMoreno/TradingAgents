"""Core operator help stays isolated from the optional supervisor runtime."""

import os
import subprocess
import sys
from pathlib import Path


def test_exec_help_does_not_open_state_or_load_supervisor(tmp_path):
    project = Path(__file__).parents[1]
    execution_home = tmp_path / "execution-home"
    script = f"""
import sqlite3
import socket
import sys
from unittest.mock import patch
from typer.testing import CliRunner
from cli.operator_main import app
runtime_home = {str(execution_home)!r}
calls = []
def forbidden(name):
    def record(*args, **kwargs):
        calls.append(name)
        raise AssertionError(name + ' must not run for CLI help')
    return record
with patch.object(sqlite3, 'connect', forbidden('state_access')), \\
     patch.object(socket, 'create_connection', forbidden('network')):
    result = CliRunner().invoke(app, ['exec', '--help'])
assert result.exit_code == 0, result.output
assert calls == [], calls
assert 'tradingagents.supervisor' not in sys.modules
assert 'mcp' not in sys.modules
assert not __import__('pathlib').Path(runtime_home).exists()
"""
    child_env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", str(tmp_path)),
        "TRADINGAGENTS_EXEC_HOME": str(execution_home),
    }
    result = subprocess.run(
        [sys.executable, "-c", script], cwd=project, env=child_env,
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, result.stderr
