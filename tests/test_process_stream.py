"""Streaming subprocess contract tests used by the agent evaluation runners."""

import os
import sys
import time

import pytest


def test_jsonl_process_delivers_lines_incrementally_and_discards_stderr(tmp_path):
    from tradingagents.evaluation.process_stream import stream_jsonl_process

    seen = []
    first_line_at = []
    script = (
        "import sys,time; "
        'print(\'{\\"type\\":\\"first\\"}\', flush=True); '
        "time.sleep(0.25); "
        "print('private stderr', file=sys.stderr, flush=True); "
        'print(\'{\\"type\\":\\"second\\"}\', flush=True)'
    )

    def consume(line):
        seen.append(line)
        first_line_at.append(time.monotonic())

    outcome = stream_jsonl_process(
        [sys.executable, "-c", script],
        cwd=tmp_path,
        env=os.environ.copy(),
        timeout_seconds=2,
        on_line=consume,
    )

    assert outcome.returncode == 0
    assert [line.strip() for line in seen] == [
        '{"type":"first"}',
        '{"type":"second"}',
    ]
    assert len(first_line_at) == 2
    assert first_line_at[1] - first_line_at[0] >= 0.2
    assert not hasattr(outcome, "stderr")


def test_jsonl_process_terminates_a_timed_out_child_without_exposing_output(tmp_path):
    from tradingagents.evaluation.process_stream import JsonlProcessError, stream_jsonl_process

    with pytest.raises(JsonlProcessError, match="timed out") as exc_info:
        stream_jsonl_process(
            [
                sys.executable,
                "-c",
                "import time; print('private output', flush=True); time.sleep(5)",
            ],
            cwd=tmp_path,
            env=os.environ.copy(),
            timeout_seconds=0.1,
            on_line=lambda _line: None,
        )

    assert "private output" not in str(exc_info.value)


def test_jsonl_process_discards_a_large_event_after_the_callback(tmp_path):
    from tradingagents.evaluation.process_stream import stream_jsonl_process

    observed_lengths = []
    payload_size = 2_000_000
    outcome = stream_jsonl_process(
        [
            sys.executable,
            "-c",
            f"import sys; sys.stdout.write('x' * {payload_size} + '\\n'); sys.stdout.flush()",
        ],
        cwd=tmp_path,
        env=os.environ.copy(),
        timeout_seconds=3,
        max_line_bytes=payload_size + 1,
        on_line=lambda line: observed_lengths.append(len(line)),
    )

    assert outcome.returncode == 0
    assert observed_lengths == [payload_size + 1]
    assert not hasattr(outcome, "stdout")


def test_jsonl_process_reports_heartbeats_without_interrupting_the_child(tmp_path):
    from tradingagents.evaluation.process_stream import stream_jsonl_process

    heartbeats = []
    outcome = stream_jsonl_process(
        [sys.executable, "-c", "import time; time.sleep(0.18); print('{}')"],
        cwd=tmp_path,
        env=os.environ.copy(),
        timeout_seconds=2,
        heartbeat_interval_seconds=0.04,
        on_line=lambda _line: None,
        on_heartbeat=heartbeats.append,
    )

    assert outcome.returncode == 0
    assert heartbeats
    assert all(value >= 0.03 for value in heartbeats)


@pytest.mark.skipif(os.name != "posix", reason="process-group cleanup is POSIX-specific")
def test_jsonl_process_timeout_kills_spawned_mcp_children(tmp_path):
    from tradingagents.evaluation.process_stream import JsonlProcessError, stream_jsonl_process

    marker = tmp_path / "escaped-child.txt"
    child_script = (
        "import pathlib,signal,time; signal.signal(signal.SIGTERM, signal.SIG_IGN); "
        f"time.sleep(0.7); pathlib.Path({str(marker)!r}).write_text('alive')"
    )
    parent_script = (
        "import subprocess,sys,time; "
        f"subprocess.Popen([sys.executable, '-c', {child_script!r}]); "
        "print('started', flush=True); time.sleep(5)"
    )

    with pytest.raises(JsonlProcessError, match="timed out"):
        stream_jsonl_process(
            [sys.executable, "-c", parent_script],
            cwd=tmp_path,
            env=os.environ.copy(),
            timeout_seconds=0.15,
            on_line=lambda _line: None,
        )
    time.sleep(0.8)

    assert not marker.exists()
