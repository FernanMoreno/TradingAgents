"""Bounded, line-oriented subprocess streaming for agent JSONL protocols."""

from __future__ import annotations

import os
import queue
import signal
import subprocess
import threading
import time
from collections.abc import Callable, Mapping, Sequence
from contextlib import suppress
from dataclasses import dataclass
from pathlib import Path


class JsonlProcessError(RuntimeError):
    """A child process failed, timed out, or emitted an oversized event."""


@dataclass(frozen=True)
class JsonlProcessOutcome:
    returncode: int
    duration_seconds: float


_QUEUE_END = object()


def stream_jsonl_process(
    command: Sequence[str],
    *,
    cwd: str | Path,
    env: Mapping[str, str],
    timeout_seconds: float,
    on_line: Callable[[str], None],
    on_heartbeat: Callable[[float], None] | None = None,
    heartbeat_interval_seconds: float = 20.0,
    max_line_bytes: int = 16 * 1024 * 1024,
) -> JsonlProcessOutcome:
    """Feed each stdout line to ``on_line`` without retaining the transcript.

    Stderr is drained concurrently and discarded. The bounded queue caps buffered
    stdout, and timed-out POSIX process groups are killed to avoid orphaned MCPs.
    """
    if timeout_seconds <= 0 or heartbeat_interval_seconds <= 0 or max_line_bytes <= 0:
        raise ValueError("process stream limits must be positive")
    started = time.monotonic()
    deadline = started + timeout_seconds
    try:
        process = subprocess.Popen(
            list(command),
            cwd=cwd,
            env=dict(env),
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            bufsize=0,
            start_new_session=(os.name == "posix"),
        )
    except OSError as exc:
        raise JsonlProcessError(
            f"child process could not be started ({type(exc).__name__})"
        ) from None

    if process.stdout is None or process.stderr is None:
        _terminate(process)
        raise JsonlProcessError("child process pipes could not be opened")

    events: queue.Queue[tuple[str, bytes | str | object]] = queue.Queue(maxsize=4)
    stopping = threading.Event()

    def enqueue(kind: str, value: bytes | str | object) -> None:
        while not stopping.is_set():
            try:
                events.put((kind, value), timeout=0.1)
                return
            except queue.Full:
                continue

    def read_stdout() -> None:
        try:
            while True:
                raw = process.stdout.readline(max_line_bytes + 1)
                if not raw:
                    enqueue("eof", _QUEUE_END)
                    return
                if len(raw) > max_line_bytes:
                    enqueue("error", "event line exceeded the configured limit")
                    return
                enqueue("line", raw)
        except (OSError, ValueError):
            enqueue("error", "child stdout could not be read")

    def drain_stderr() -> None:
        try:
            while process.stderr.read(8192):
                pass
        except (OSError, ValueError):
            pass

    stdout_thread = threading.Thread(target=read_stdout, name="agent-jsonl-stdout", daemon=True)
    stderr_thread = threading.Thread(target=drain_stderr, name="agent-jsonl-stderr", daemon=True)
    stdout_thread.start()
    stderr_thread.start()
    last_heartbeat = started
    eof = False
    try:
        while not eof:
            now = time.monotonic()
            remaining = deadline - now
            if remaining <= 0:
                raise JsonlProcessError("child process timed out")
            wait_for = min(
                remaining, max(0.01, heartbeat_interval_seconds - (now - last_heartbeat))
            )
            try:
                kind, value = events.get(timeout=wait_for)
            except queue.Empty:
                now = time.monotonic()
                if on_heartbeat is not None:
                    with suppress(Exception):
                        on_heartbeat(now - started)
                last_heartbeat = now
                continue

            if kind == "eof":
                eof = True
            elif kind == "error":
                raise JsonlProcessError(str(value))
            elif kind == "line":
                try:
                    line = bytes(value).decode("utf-8")
                except UnicodeDecodeError:
                    raise JsonlProcessError("child emitted a non-UTF-8 JSONL event") from None
                try:
                    on_line(line)
                except BaseException:
                    raise

        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise JsonlProcessError("child process timed out")
        try:
            returncode = process.wait(timeout=remaining)
        except subprocess.TimeoutExpired:
            raise JsonlProcessError("child process timed out") from None
        return JsonlProcessOutcome(
            returncode=returncode,
            duration_seconds=time.monotonic() - started,
        )
    except BaseException:
        stopping.set()
        _terminate(process)
        raise
    finally:
        stopping.set()
        for pipe in (process.stdout, process.stderr):
            with suppress(OSError):
                pipe.close()
        stdout_thread.join(timeout=0.2)
        stderr_thread.join(timeout=0.2)


def _terminate(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        if os.name == "posix":
            with suppress(OSError):
                os.killpg(process.pid, signal.SIGTERM)
        else:
            with suppress(OSError):
                process.terminate()
        with suppress(OSError, subprocess.TimeoutExpired):
            process.wait(timeout=0.25)
    # The CLI may exit on SIGTERM while a spawned MCP child ignores it. Kill any
    # remaining members of our private process group even when the CLI exited.
    if os.name == "posix":
        with suppress(OSError):
            os.killpg(process.pid, signal.SIGKILL)
    elif process.poll() is None:
        with suppress(OSError):
            process.kill()
    with suppress(OSError, subprocess.TimeoutExpired):
        process.wait(timeout=0.5)
