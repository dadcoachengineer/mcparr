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
import time
from pathlib import Path
from typing import Any, ClassVar

import anyio
import httpx
import pytest
import uvicorn
import yaml
from loop_clock import LoopClock, loop_clock
from test_http import INITIALIZE, Harness

from mcparr import cli
from mcparr.credentials import new_mcp_token, open_credential_file, save_credential_file
from mcparr.db import Database
from mcparr.http import MCP_BODY_SECONDS, HttpApp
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


def test_the_server_stays_up_for_its_streams_until_the_calls_in_flight_have_ended() -> None:
    # #491: a call's error result is written to a stream that is still open, since the MCP
    # library's streams end when ``should_exit`` is true.
    guard = StopGuard()
    server = Server(uvicorn.Config(lambda *args: None), guard)
    server.calls_ended = False
    server.handle_exit(signal.SIGTERM, None)
    assert guard.begun
    assert not server.should_exit
    server.calls_ended = True
    assert server.should_exit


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


STARTUP_SECONDS = 180  # real seconds a cold start may take on a machine that is busy
ANSWER_SECONDS = 5.0  # how long what holds the port has to answer a plain request: MCParr does


TRIES = 3


def _start_server(
    tmp_path: Path, instances: list[dict[str, str]] | None = None
) -> tuple[subprocess.Popen[bytes], int, str]:
    """Start the server as its own process and return it once it answers on its port.

    It waits as long as the process lives, up to ``STARTUP_SECONDS``, and not a fixed few seconds:
    a cold start of a process on a busy machine takes as long as it takes. The port is chosen
    before the process binds it, so another process may take it in between: then the server ends
    and says in its own output that the address is in use, and only then is it started again, on a
    new port. Any other end of the server fails at once, with its output: a crash at the start must
    not hide behind a second try. Each try writes ``server-<n>.log``."""
    for attempt in range(1, TRIES + 1):
        port = _free_port()
        token = _write_server(tmp_path, port)
        if instances:
            config = yaml.safe_load((tmp_path / "config.yaml").read_text(encoding="utf-8"))
            config["instances"] = instances
            (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
        with (tmp_path / f"server-{attempt}.log").open("wb") as out:
            process = subprocess.Popen(
                [sys.executable, "-m", "mcparr"],
                env={**os.environ, "MCPARR_DATA_DIR": str(tmp_path)},
                stdout=out,
                stderr=out,
            )
        deadline = time.monotonic() + STARTUP_SECONDS
        while process.poll() is None and time.monotonic() < deadline:
            try:
                # Something answers HTTP there: not a socket another test opened on the same port.
                httpx.get(f"http://127.0.0.1:{port}/", timeout=ANSWER_SECONDS)
            except httpx.TransportError:
                threading.Event().wait(0.05)
            else:
                return process, port, token
        if process.poll() is None:
            process.kill()
            process.wait()
            pytest.fail(
                f"try {attempt} of {TRIES}: the server did not answer in {STARTUP_SECONDS} s:\n"
                f"{_log_tail(tmp_path)}"
            )
        if "already in use" not in _log_tail(tmp_path).lower():
            pytest.fail(
                f"try {attempt} of {TRIES}: the server ended with code {process.returncode} "
                f"before it answered, and not because its port was taken:\n{_log_tail(tmp_path)}"
            )
    pytest.fail(f"the port was taken on each of {TRIES} tries:\n{_log_tail(tmp_path)}")


def _log_tail(tmp_path: Path) -> str:
    """What the server process wrote last (the latest try's log), for a failed assertion."""
    logs = sorted(tmp_path.glob("server-*.log"))
    return logs[-1].read_text(encoding="utf-8", errors="replace")[-2000:] if logs else ""


def test_a_port_that_another_process_took_is_not_the_servers(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # What the helper of the two tests above does when the port it chose is taken before the server
    # binds it: whatever listens there never answers, the server ends, and it starts on a new port.
    taken = socket.create_server(("127.0.0.1", 0))
    ports = iter([int(taken.getsockname()[1])])
    real = _free_port
    monkeypatch.setattr(sys.modules[__name__], "_free_port", lambda: next(ports, None) or real())
    monkeypatch.setattr(sys.modules[__name__], "ANSWER_SECONDS", 1.0)
    try:
        process, port, _ = _start_server(tmp_path)
        try:
            assert port != taken.getsockname()[1]
            assert process.poll() is None
        finally:
            process.kill()
            process.wait()
    finally:
        taken.close()


def test_a_server_that_ends_at_its_first_start_for_another_reason_fails_at_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Not a taken port: a crash at the start is reported with the try and the server's own words,
    # and is not hidden by a second start that would work.
    real = subprocess.Popen
    starts: list[int] = []

    def crash_first(command: list[str], **kwargs: Any) -> subprocess.Popen[bytes]:
        starts.append(1)
        if len(starts) == 1:
            command = [
                sys.executable,
                "-c",
                "import sys; print('boom: no bind involved'); sys.exit(3)",
            ]
        return real(command, **kwargs)

    monkeypatch.setattr(subprocess, "Popen", crash_first)
    with pytest.raises(
        pytest.fail.Exception, match=r"(?s)try 1 of 3.*code 3.*boom: no bind involved"
    ):
        _start_server(tmp_path)
    assert len(starts) == 1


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
    process, port, token = _start_server(tmp_path)
    try:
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


# --- #491, #492: what a client of a stop is told --------------------------------------------------


async def _web_call(app: HttpApp, sent: list[Any], outside: anyio.CancelScope) -> None:
    async def receive() -> dict[str, Any]:
        await anyio.sleep_forever()
        raise AssertionError

    async def send(message: Any) -> None:
        sent.append(message)

    scope = {
        "type": "http",
        "method": "GET",
        "path": "/page",
        "headers": [(b"host", b"localhost")],
    }
    with outside:
        await app(scope, receive, send)


def _app(tmp_path: Path, web: Any) -> HttpApp:
    harness = Harness(tmp_path, {"http_transport": {"enabled": True}})
    return HttpApp(harness.service.server, lambda: harness.runtime, web)


async def test_a_request_cancelled_before_it_answered_is_told_503_and_close(
    tmp_path: Path,
) -> None:
    entered = anyio.Event()

    async def hanging(scope: Any, receive: Any, send: Any) -> None:
        entered.set()
        await anyio.sleep_forever()

    sent: list[Any] = []
    outside = anyio.CancelScope()
    async with anyio.create_task_group() as group:
        group.start_soon(_web_call, _app(tmp_path, hanging), sent, outside)
        with anyio.fail_after(30):
            await entered.wait()
        outside.cancel()
    [start, body] = sent
    assert start["status"] == 503
    assert (b"connection", b"close") in start["headers"]
    assert body["body"] == b"MCParr is stopping\n"


async def test_a_request_that_failed_is_not_told_503(tmp_path: Path) -> None:
    async def failing(scope: Any, receive: Any, send: Any) -> None:
        raise ValueError("a fault of the server")

    sent: list[Any] = []
    with pytest.raises(ValueError, match="a fault of the server"):
        await _web_call(_app(tmp_path, failing), sent, anyio.CancelScope())
    assert sent == []


async def test_a_request_cancelled_after_it_began_to_answer_is_not_told_503(
    tmp_path: Path,
) -> None:
    began = anyio.Event()

    async def answering_then_hanging(scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        began.set()
        await anyio.sleep_forever()

    sent: list[Any] = []
    outside = anyio.CancelScope()
    async with anyio.create_task_group() as group:
        group.start_soon(_web_call, _app(tmp_path, answering_then_hanging), sent, outside)
        with anyio.fail_after(30):
            await began.wait()
        outside.cancel()
    assert [m["type"] for m in sent] == ["http.response.start"]


def test_sigterm_during_a_tool_call_ends_it_with_an_error_the_client_reads(
    tmp_path: Path,
) -> None:
    # The app never answers, so the call is in flight when the signal comes: it is known to be when
    # the app has accepted the connection.
    app = socket.create_server(("127.0.0.1", 0))
    app.settimeout(STARTUP_SECONDS)
    instances = [
        {"name": "flare", "kind": "flaresolverr", "url": f"http://127.0.0.1:{app.getsockname()[1]}"}
    ]
    process: subprocess.Popen[bytes] | None = None
    answers: list[str] = []
    try:
        process, port, token = _start_server(tmp_path, instances)
        url = f"http://127.0.0.1:{port}/mcp"
        headers = {
            "authorization": f"Bearer {token}",
            "accept": "application/json, text/event-stream",
            "content-type": "application/json",
        }
        opened = httpx.post(url, headers=headers, timeout=120, json=INITIALIZE)
        headers["mcp-session-id"] = opened.headers["mcp-session-id"]
        httpx.post(
            url,
            headers=headers,
            timeout=120,
            json={"jsonrpc": "2.0", "method": "notifications/initialized"},
        )

        def call() -> None:
            reply = httpx.post(
                url,
                headers=headers,
                timeout=120,
                json={
                    "jsonrpc": "2.0",
                    "id": 2,
                    "method": "tools/call",
                    "params": {"name": "flaresolverr_health", "arguments": {}},
                },
            )
            answers.append(reply.text)

        caller = threading.Thread(target=call)
        caller.start()
        connection, _ = app.accept()
        process.send_signal(signal.SIGTERM)
        assert process.wait(timeout=120) == 0, _log_tail(tmp_path)
        caller.join(120)
        connection.close()
    finally:
        app.close()
        if process is not None and process.poll() is None:
            process.kill()
            process.wait()
    shown = _log_tail(tmp_path)
    assert len(answers) == 1, shown
    assert "interrupted: MCParr is stopping" in answers[0], answers[0] + shown
    assert '"isError":true' in answers[0].replace(" ", "")
    database = Database(tmp_path / "mcparr.db")
    [entry] = database.recent_activity()
    assert (entry.tool, entry.outcome, entry.reason) == ("flaresolverr_health", "error", "stopped")
    lines = [r.message for r in database.logs_after(0)]
    assert any(CUT_LINE in m and "1 tool calls ended: flaresolverr_health" in m for m in lines)
