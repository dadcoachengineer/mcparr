"""Stopping the server process within Docker's 10 seconds (#449)."""

from __future__ import annotations

import asyncio
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
from pathlib import Path
from typing import Any, ClassVar

import anyio
import pytest
import uvicorn
import yaml
from loop_clock import LoopClock, loop_clock

from mcparr import cli
from mcparr.credentials import new_mcp_token, open_credential_file, save_credential_file
from mcparr.db import Database
from mcparr.http import MCP_BODY_SECONDS
from mcparr.kinds import KINDS
from mcparr.stop import EXIT_CUT, GRACE_SECONDS, Server, StopGuard, watch_uvicorn

pytestmark = pytest.mark.anyio

CUT_LINE = "stop cut something off"
SECRET_BODY = b'{"jsonrpc": "2.0", "client-data-0000": "'


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _cut_lines(caplog: pytest.LogCaptureFixture) -> list[str]:
    return [r.getMessage() for r in caplog.records if CUT_LINE in r.getMessage()]


class _Ended:
    """Stands in for the end of the process: records the code and lets a test wait for it."""

    def __init__(self) -> None:
        self.codes: list[int] = []
        self.event = threading.Event()

    def __call__(self, code: int) -> None:
        self.codes.append(code)
        self.event.set()


async def _never_ending_work() -> None:
    await anyio.sleep_forever()


_never_ending_work.__module__ = "mcparr.fake"  # anyio names a task for its function and module


# --- the guard ----------------------------------------------------------------------------------


async def test_a_stop_that_takes_too_long_is_ended_and_says_what_it_cut(
    caplog: pytest.LogCaptureFixture,
) -> None:
    ended = _Ended()
    guard = StopGuard(0.01, enforce=True, end=ended, poll=0.005)
    guard.arm()
    caplog.set_level(logging.WARNING)
    async with anyio.create_task_group() as group:
        group.start_soon(_never_ending_work)
        await anyio.sleep(0)
        guard.begin()
        guard.begin()  # a second signal does not start a second clock
        assert await anyio.to_thread.run_sync(ended.event.wait, 60)
        group.cancel_scope.cancel()
    assert ended.codes == [EXIT_CUT]
    lines = _cut_lines(caplog)
    assert len(lines) == 1
    assert "mcparr.fake._never_ending_work" in lines[0]
    assert "seconds after the signal" in lines[0]


async def test_a_stop_that_ends_in_time_is_not_forced() -> None:
    ended = _Ended()
    guard = StopGuard(3600, enforce=True, end=ended)
    guard.arm()
    guard.begin()
    guard.finish()
    guard.disarm()
    assert guard.begun
    assert ended.codes == []


async def test_an_armed_guard_that_was_never_begun_leaves_the_process_alone() -> None:
    ended = _Ended()
    guard = StopGuard(0.001, enforce=True, end=ended, poll=0.002)
    guard.arm()
    # Absence cannot be waited for: this is some 100 looks of the watchdog at a budget that a
    # begun stop would have used up 1000 times over. The end is a recorder, so a failure is an
    # assertion and not the end of the test run.
    await anyio.sleep(0.2)
    guard.disarm()
    assert not guard.begun
    assert ended.codes == []


async def test_a_guard_that_does_not_enforce_ends_nothing() -> None:
    ended = _Ended()
    guard = StopGuard(0.01, end=ended)
    watchdogs = [t for t in threading.enumerate() if t.name == "stop guard"]
    guard.arm()
    guard.begin()
    assert guard.begun
    # Nothing was started that could end the process: the watchdog is the only thing that does.
    assert [t for t in threading.enumerate() if t.name == "stop guard"] == watchdogs
    assert ended.codes == []


async def test_what_uvicorn_cancels_is_said_once_by_mcparr_and_not_by_uvicorn(
    caplog: pytest.LogCaptureFixture,
) -> None:
    guard = StopGuard()
    unwatch = watch_uvicorn(guard)
    caplog.set_level(logging.WARNING)
    try:
        logging.getLogger("uvicorn.error").error(
            "Cancel %s running task(s), timeout graceful shutdown exceeded", 2
        )
    finally:
        unwatch()
    guard.finish()
    guard.finish()
    assert [r.name for r in caplog.records] == ["mcparr.stop"]
    assert _cut_lines(caplog) == [
        f"{CUT_LINE}: 2 open requests cancelled after {GRACE_SECONDS} seconds"
    ]


async def test_a_stop_that_cut_nothing_says_nothing(caplog: pytest.LogCaptureFixture) -> None:
    guard = StopGuard()
    caplog.set_level(logging.WARNING)
    guard.begin()
    guard.finish()
    assert _cut_lines(caplog) == []


def test_a_signal_ends_the_server_by_itself_and_starts_the_clock() -> None:
    guard = StopGuard()
    server = Server(uvicorn.Config(lambda *args: None), guard)
    server.handle_exit(signal.SIGTERM, None)
    assert server.should_exit
    assert guard.begun
    # uvicorn would send the signal to the process again after it served, which ends a process
    # that is not PID 1 before anything after the server is done.
    assert server._captured_signals == []
    assert not server.force_exit
    server.handle_exit(signal.SIGINT, None)
    assert server.force_exit


async def test_main_gives_the_server_a_guard_that_ends_the_process(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    seen: list[StopGuard | None] = []

    async def serve(*args: Any, guard: StopGuard | None = None, **kwargs: Any) -> None:
        seen.append(guard)

    monkeypatch.setattr(cli, "serve_http", serve)
    assert (
        await anyio.to_thread.run_sync(lambda: cli.main(["--data-dir", str(tmp_path)], env={})) == 0
    )
    assert len(seen) == 1
    assert seen[0] is not None
    assert seen[0]._enforce
    assert seen[0]._watchdog is not None
    seen[0].disarm()


class _Silent(logging.Handler):
    def emit(self, record: logging.LogRecord) -> None:
        pass


async def test_a_second_signal_inside_the_first_handler_does_not_stop_the_guard(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ended = _Ended()
    guard = StopGuard(0.01, enforce=True, end=ended, poll=0.005, say_seconds=0.05)
    inside: list[bool] = []
    real = asyncio.get_running_loop

    def loop_and_a_signal() -> asyncio.AbstractEventLoop:
        # What the first handler does first: a second signal arrives right there.
        if not inside:
            inside.append(True)
            signal.raise_signal(signal.SIGINT)
        return real()

    monkeypatch.setattr("mcparr.stop.asyncio.get_running_loop", loop_and_a_signal)
    guard.arm()
    server = Server(uvicorn.Config(lambda *args: None), guard)
    before = {
        sig: signal.signal(sig, server.handle_exit) for sig in (signal.SIGTERM, signal.SIGINT)
    }
    try:
        signal.raise_signal(signal.SIGTERM)
    finally:
        for sig, handler in before.items():
            signal.signal(sig, handler)
    monkeypatch.undo()
    assert inside
    assert await anyio.to_thread.run_sync(ended.event.wait, 60)
    assert ended.codes == [EXIT_CUT]


async def test_a_signal_while_the_main_thread_holds_the_log_still_ends_the_process() -> None:
    ended = _Ended()
    guard = StopGuard(0.01, enforce=True, end=ended, poll=0.005, say_seconds=0.05)
    guard.arm()
    held = _Silent()
    logger = logging.getLogger("mcparr.stop")
    logger.addHandler(held)
    held.acquire()  # a log line being written by this thread, as a signal interrupts it
    try:
        guard.begin()
        assert await anyio.to_thread.run_sync(ended.event.wait, 60)
    finally:
        held.release()
        logger.removeHandler(held)
    assert ended.codes == [EXIT_CUT]


# --- a request to /mcp whose body does not arrive ----------------------------------------------


def _write_server(tmp_path: Path, port: int) -> str:
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump(
            {
                "server": {
                    "port": port,
                    "bind": "127.0.0.1",
                    "http_transport": {"enabled": True},
                    "allowed_hosts": ["127.0.0.1"],
                }
            }
        ),
        encoding="utf-8",
    )
    open_credential_file(tmp_path, create=True)
    token, credentials = new_mcp_token(open_credential_file(tmp_path, create=False))
    save_credential_file(tmp_path, credentials)
    return token


def _half_a_body(port: int, token: str, *, expect: bool = False) -> socket.socket:
    sock = socket.create_connection(("127.0.0.1", port), timeout=30)
    head = (
        f"POST /mcp HTTP/1.1\r\nHost: 127.0.0.1:{port}\r\n"
        "Accept: application/json, text/event-stream\r\nContent-Type: application/json\r\n"
        f"Authorization: Bearer {token}\r\nContent-Length: 500\r\n"
        f"{'Expect: 100-continue\r\n' if expect else ''}\r\n"
    )
    sock.sendall(head.encode() + SECRET_BODY)
    return sock


class _Captured(Server):
    """The server the process runs, kept for a test to look into."""

    instances: ClassVar[list[_Captured]] = []

    def __init__(self, config: uvicorn.Config, guard: StopGuard) -> None:
        super().__init__(config, guard)
        _Captured.instances.append(self)


async def _running(server: Server) -> None:
    """Until the server holds a request: a request that has begun is open, a body or not."""
    with anyio.fail_after(30):
        while not server.server_state.tasks:
            await anyio.sleep(0.01)


async def _stopped(clock: LoopClock, stop: anyio.Event, finished: anyio.Event) -> None:
    """Stop the server and wait until it has stopped, moving the loop's clock on a second at a time,
    so that a deadline passes at once, whatever the speed of the machine."""
    stop.set()
    for _ in range(10_000):
        if finished.is_set():
            return
        await clock.forward(1)
        await anyio.sleep(0.001)


async def test_a_body_that_does_not_arrive_is_answered_408_after_the_fixed_time(
    tmp_path: Path,
) -> None:
    port = _free_port()
    token = _write_server(tmp_path, port)
    _Captured.instances = []
    stop = anyio.Event()
    finished = anyio.Event()

    async def serve() -> None:
        await cli.serve_http(tmp_path, kinds=KINDS, env={}, stop=stop)
        finished.set()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(cli, "Server", _Captured)
        async with anyio.create_task_group() as group:
            group.start_soon(serve)
            with anyio.fail_after(30):
                while not _Captured.instances or not _Captured.instances[0].started:
                    await anyio.sleep(0.01)
            sock = _half_a_body(port, token)
            await _running(_Captured.instances[0])
            with loop_clock() as clock:
                await clock.forward(MCP_BODY_SECONDS + 1)
                answer = await anyio.to_thread.run_sync(lambda: sock.recv(4096))
                sock.close()
                await _stopped(clock, stop, finished)
    assert answer.startswith(b"HTTP/1.1 408")
    assert b"connection: close" in answer.lower()
    refusals = [r.message for r in Database(tmp_path / "mcparr.db").logs_after(0)]
    assert [m for m in refusals if "body not complete" in m] == [
        "request refused: MCP request body not complete in time"
    ]


# --- the whole stop ----------------------------------------------------------------------------


async def test_a_stop_with_a_request_that_never_finishes_ends_within_the_grace_time(
    tmp_path: Path,
) -> None:
    port = _free_port()
    token = _write_server(tmp_path, port)
    _Captured.instances = []
    stop = anyio.Event()
    finished = anyio.Event()

    async def serve() -> None:
        await cli.serve_http(tmp_path, kinds=KINDS, env={}, stop=stop)
        finished.set()

    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(cli, "Server", _Captured)
        async with anyio.create_task_group() as group:
            group.start_soon(serve)
            with anyio.fail_after(30):
                while not _Captured.instances or not _Captured.instances[0].started:
                    await anyio.sleep(0.01)
            sock = _half_a_body(port, token)
            await _running(_Captured.instances[0])
            with loop_clock() as clock:
                await _stopped(clock, stop, finished)
            sock.close()
    assert finished.is_set()
    stored = [r.message for r in Database(tmp_path / "mcparr.db").logs_after(0)]
    stopping = stored[[CUT_LINE in m for m in stored].index(True) :]
    # One line says it, and it is the last: no traceback of the request uvicorn cancelled.
    assert stopping == [f"{CUT_LINE}: 1 open requests cancelled after {GRACE_SECONDS} seconds"]
    assert "client-data-0000" not in " ".join(stored)


def test_sigterm_with_a_stalled_client_ends_the_process_by_itself(tmp_path: Path) -> None:
    port = _free_port()
    token = _write_server(tmp_path, port)
    env = {**os.environ, "MCPARR_DATA_DIR": str(tmp_path)}
    process = subprocess.Popen(
        [sys.executable, "-m", "mcparr"],
        env=env,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        for _ in range(600):
            try:
                socket.create_connection(("127.0.0.1", port), timeout=1).close()
                break
            except OSError:
                threading.Event().wait(0.05)
        # A body that never arrives, a request open: before #449 the process was still running a
        # minute later. With "Expect: 100-continue" the server answers "100 Continue" when the
        # request starts to read its body, so that is the moment the request is open, however slow
        # the machine. The waits are long so that a slow machine does not fail them; none is the
        # measure of how fast MCParr ends.
        sock = _half_a_body(port, token, expect=True)
        assert b"100 Continue" in sock.recv(4096)
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=120) == 0
        sock.close()
    finally:
        if process.poll() is None:
            process.kill()
            process.wait()
    lines = [r.message for r in Database(tmp_path / "mcparr.db").logs_after(0)]
    assert any(CUT_LINE in line and "1 open requests cancelled" in line for line in lines)
