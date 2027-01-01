"""The application log's line for an app that could not be reached: one warning that says which
app and what failed, the full error at debug level, and no credential in either."""

from __future__ import annotations

import asyncio
import dataclasses
import errno
import io
import socket
import ssl
import threading
import urllib.parse
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anyio
import httpx
import markers_service as ms
import mcp_types as types
import pytest
import trustme
import yaml

from mcparr.applog import configure_logging
from mcparr.cli import tool_names
from mcparr.config import LogDestination
from mcparr.credentials import open_credential_file
from mcparr.db import Database
from mcparr.health import Health
from mcparr.kinds import KINDS
from mcparr.logexport.format import app_entry
from mcparr.logexport.format import record as export_record
from mcparr.logins import LoginLocks, login_gate
from mcparr.outbound import down
from mcparr.outbound.client import ServiceClient, ServiceError
from mcparr.runtime import load_runtime
from mcparr.safety import redact
from mcparr.service import McpService
from mcparr.tools import stack

pytestmark = pytest.mark.anyio

URL = "http://192.0.2.10:8989"
KEY = "fake-api-key-held-0001"
PASSWORD = "fake pass&word/0001"
BEARER = "fake-bearer-0123456789abcdef"
PASSKEY = "0123456789abcdef0123456789abcdef"
ENCODED = urllib.parse.quote(PASSWORD, safe="")
# Each secret in a message's own words, in a URL's user part, path and query, encoded too.
TEXTS = (
    f"the key {KEY} and the password {PASSWORD}",
    f"Authorization: Bearer {BEARER}",
    f"http://fake-user:{ENCODED}@192.0.2.10:8989/api",
    f"http://tracker.example.com/{PASSKEY}/announce",
    f"http://192.0.2.10:8989/api?apikey={KEY}&password={ENCODED}&passkey={PASSKEY}",
    f"http%3A%2F%2Ftracker.example.com%2F{PASSKEY}%2Fannounce",
    f"GET /{KEY}/{ENCODED} HTTP/1.1",
)
SECRETS = (KEY, PASSWORD, ENCODED, BEARER, PASSKEY, "fake pass", "word/0001")
LINE = "Sonarr (shows): can't be reached: connection refused"


@pytest.fixture(autouse=True)
def _a_new_minute() -> Iterator[None]:
    down.line._last.clear()
    yield
    down.line._last.clear()


def destination(form: str) -> LogDestination:
    return LogDestination.model_validate(
        {"name": "c", "host": "192.0.2.20", "transport": "tcp", "message": form}
    )


class Log:
    def __init__(self, tmp_path: Path, level: str = "info") -> None:
        self.db = Database(tmp_path / "mcparr.db")
        self.stream = io.StringIO()
        configure_logging(self.db, process="server", level=level, stdio=False, stream=self.stream)

    def lines(self, level: str) -> list[str]:
        return [r.message for r in self.db.logs_after() if r.level == level]

    def everywhere(self) -> list[str]:
        """The text at every handler: the console, the database (the log page reads it) and the
        export of it in both formats."""
        exported = [
            export_record(
                app_entry(r),
                destination(form),
                hostname="box",
            ).decode()
            for r in self.db.logs_after()
            for form in ("text", "json")
        ]
        return [self.stream.getvalue(), *(r.message for r in self.db.logs_after()), *exported]


def service(tmp_path: Path, log: Log, handler: Callable[[httpx.Request], httpx.Response]) -> Any:
    config = {
        "instances": [
            {
                "kind": "sonarr",
                "name": "shows",
                "url": URL,
                "credential": {"api_key": {"env": "ARR_KEY"}},
            },
            {
                "kind": "qbittorrent",
                "name": "main",
                "url": URL,
                "credential": {"username": {"env": "QB_USER"}, "password": {"env": "QB_PASS"}},
            },
        ]
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    runtime = load_runtime(
        tmp_path,
        kinds={k: v.schema for k, v in KINDS.items()},
        tools=tool_names(KINDS),
        env={"ARR_KEY": KEY, "QB_USER": "fake-user", "QB_PASS": PASSWORD},
        create_credentials=True,
    )
    for name in ("ARR_KEY", "QB_USER", "QB_PASS"):
        log.db.confirm_binding(f"env:{name}", URL)
    redact.hold_for_process(redact.HeldSecrets(runtime.held_values()))
    return McpService(
        runtime=runtime,
        kinds=KINDS,
        db=log.db,
        health=Health(),
        transport=httpx.MockTransport(handler),
    )


async def call(made: McpService, tool: str, **arguments: Any) -> None:
    result = await made._call_tool(
        ms.context(http=True), types.CallToolRequestParams(name=tool, arguments=arguments)
    )
    assert isinstance(result, types.CallToolResult)


def refused(text: str) -> Callable[[httpx.Request], httpx.Response]:
    """A refused connection whose error and the error behind it hold ``text``."""

    def handler(request: httpx.Request) -> httpx.Response:
        try:
            raise ConnectionRefusedError(61, f"refused: {text}")
        except ConnectionRefusedError as cause:
            raise httpx.ConnectError(f"all attempts failed: {text}") from cause

    return handler


@pytest.mark.parametrize(
    ("tool", "arguments"),
    [
        ("stack_health", {}),
        ("sonarr_queue", {}),
        ("stack_find", {"title": "Example"}),
        ("stack_timeline", {}),
    ],
)
async def test_each_path_writes_one_line_and_no_secret(
    tmp_path: Path, tool: str, arguments: dict[str, Any]
) -> None:
    log = Log(tmp_path)
    await call(service(tmp_path, log, refused(" ".join(TEXTS))), tool, **arguments)
    said = [m for m in log.lines("warning") if "shows" in m]
    assert said == [LINE]
    assert not log.lines("error")
    assert not log.lines("debug")
    assert "Traceback" not in log.stream.getvalue()
    for text in log.everywhere():
        assert not [s for s in SECRETS if s in text]


@pytest.mark.parametrize("secret_text", TEXTS)
async def test_debug_has_the_full_error_masked_at_every_handler(
    tmp_path: Path, secret_text: str
) -> None:
    log = Log(tmp_path, "debug")
    await call(service(tmp_path, log, refused(secret_text)), "sonarr_queue")
    [full] = [m for m in log.lines("debug") if "the full error" in m]
    assert full.startswith("Sonarr (shows): the full error")
    # Both errors of the chain, with their tracebacks.
    assert full.count("Traceback (most recent call last)") >= 2
    assert "ConnectionRefusedError" in full
    assert "httpx.ConnectError" in full
    for text in log.everywhere():
        assert not [s for s in SECRETS if s in text], text


async def test_the_line_carries_the_logs_own_time(tmp_path: Path) -> None:
    log = Log(tmp_path)
    await call(service(tmp_path, log, refused("x")), "sonarr_queue")
    [row] = [r for r in log.db.logs_after() if r.message == LINE]
    console = next(x for x in log.stream.getvalue().splitlines() if LINE in x)
    datetime.strptime(console[:23], "%Y-%m-%d %H:%M:%S,%f")
    year = str(datetime.fromtimestamp(row.time, UTC).year)  # the exported record is in UTC
    for form in ("text", "json"):
        assert year in export_record(app_entry(row), destination(form), hostname="box").decode()


async def test_failures_within_a_minute_are_one_line(tmp_path: Path) -> None:
    log = Log(tmp_path)
    made = service(tmp_path, log, refused("x"))
    for _ in range(3):
        await call(made, "sonarr_queue")
    assert log.lines("warning") == [LINE]


@pytest.mark.parametrize(
    "error",
    [
        httpx.RemoteProtocolError("illegal status line: SSH-2.0-fake"),
        httpx.ProxyError("no"),
        httpx.ConnectError("something else"),
    ],
)
async def test_an_error_outside_the_list_gets_no_short_line(
    tmp_path: Path, error: httpx.HTTPError
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise error

    log = Log(tmp_path, "debug")
    await call(service(tmp_path, log, handler), "sonarr_queue")
    assert not [m for m in log.lines("warning") + log.lines("debug") if "reached" in m]


async def test_an_unexpected_error_keeps_its_traceback(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise RuntimeError("a bug of our own")

    log = Log(tmp_path)
    await call(service(tmp_path, log, handler), "stack_health", instance="shows")
    [full] = [m for m in log.lines("error") if m.startswith("probe of shows failed")]
    assert "Traceback" in full
    assert "a bug of our own" in full
    assert not [m for m in log.lines("warning") if "reached" in m]


async def test_an_app_that_answers_with_an_error_keeps_its_old_lines(tmp_path: Path) -> None:
    log = Log(tmp_path)
    made = service(tmp_path, log, lambda request: httpx.Response(500))
    await call(made, "stack_health", instance="shows")
    said = log.lines("warning")
    assert "the warnings of shows were not read (ServiceError)" in said
    assert not [m for m in said if "reached" in m]


async def test_a_probe_cut_by_its_deadline_is_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    async def never(client: ServiceClient) -> Any:
        await anyio.sleep_forever()

    monkeypatch.setattr(stack, "PROBE_DEADLINE_SECONDS", 0.05)
    log = Log(tmp_path)
    kind = KINDS["sonarr"]
    assert kind.request_list is not None
    client = ServiceClient("shows", URL, kind.request_list)
    result = await stack.run_probe(
        dataclasses.replace(kind, probe=never),
        client,
        "shows",
    )
    assert result.state == "unreachable"
    assert log.lines("warning") == ["Sonarr (shows): can't be reached: timed out"]
    # What Test reads to leave out its own line (#688): only where the line was written.
    assert result.logged_down
    again = ServiceClient("shows", URL, kind.request_list)
    counted = await stack.run_probe(dataclasses.replace(kind, probe=never), again, "shows")
    assert (counted.state, counted.logged_down) == ("unreachable", False)


async def test_a_call_cut_by_the_clients_deadline_is_one_line(tmp_path: Path) -> None:
    async def slow(request: httpx.Request) -> httpx.Response:
        await anyio.sleep_forever()
        raise AssertionError

    log = Log(tmp_path)
    kind = KINDS["sonarr"]
    assert kind.request_list is not None
    client = ServiceClient(
        "shows",
        URL,
        kind.request_list,
        timeout=0.05,
        deadline=0.05,
        transport=httpx.MockTransport(slow),
    )
    with pytest.raises(ServiceError, match="timed out"):
        await client.send("status")
    await client.aclose()
    assert log.lines("warning") == ["Sonarr (shows): can't be reached: timed out"]


class _Cut(httpx.AsyncByteStream):
    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield b"{"
        raise httpx.ReadError("x")


async def test_a_connection_dropped_partway_through_an_answer_is_one_line(tmp_path: Path) -> None:
    log = Log(tmp_path)
    made = service(tmp_path, log, lambda request: httpx.Response(200, stream=_Cut()))
    await call(made, "sonarr_queue")
    assert log.lines("warning") == ["Sonarr (shows): can't be reached: connection dropped"]


async def test_a_login_that_is_never_answered_is_one_line(tmp_path: Path) -> None:
    async def slow(request: httpx.Request) -> httpx.Response:
        await anyio.sleep_forever()
        raise AssertionError

    log = Log(tmp_path)
    kind = KINDS["qbittorrent"]
    assert kind.request_list is not None
    credentials = {"username": "fake-user", "password": PASSWORD}
    client = ServiceClient(
        "main",
        URL,
        kind.narrowed(kind.probe_requests),
        timeout=0.05,
        deadline=0.05,
        transport=httpx.MockTransport(slow),
        login=login_gate(
            kind,
            "main",
            credentials,
            log.db,
            open_credential_file(tmp_path, create=True),
            LoginLocks(),
        ),
    )
    with pytest.raises(ServiceError, match="timed out"):
        await client.send("version")
    await client.aclose()
    assert log.lines("warning") == ["qBittorrent (main): can't be reached: timed out"]


async def test_a_list_cut_by_the_clients_deadline_adds_no_second_line(tmp_path: Path) -> None:
    """The line about the list that was not read goes to debug: the app has its own line."""

    async def answered(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/health"):
            await anyio.sleep_forever()
        return httpx.Response(200, json={"version": "4.0.1.0", "appName": "Sonarr"})

    log = Log(tmp_path, "debug")
    kind = KINDS["sonarr"]
    assert kind.request_list is not None
    client = ServiceClient(
        "shows",
        URL,
        kind.narrowed(set(kind.probe_requests) | set(kind.warning_requests)),
        timeout=0.05,
        deadline=0.05,
        transport=httpx.MockTransport(answered),
    )
    result = await stack.run_probe(kind, client, "shows", warnings=True)
    assert result.state == "ok"
    assert log.lines("warning") == ["Sonarr (shows): can't be reached: timed out"]
    assert "the warnings of shows were not read (ServiceError)" in log.lines("debug")


# --- what is on the list, from real sockets -------------------------------------------------------


@contextmanager
def server(answer: bytes | None) -> Iterator[int]:
    """A server on this machine that reads a request, sends ``answer`` and closes; None never
    answers."""
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    sock.listen(5)
    held: list[socket.socket] = []

    def serve() -> None:
        while True:
            try:
                connection, _ = sock.accept()
            except OSError:
                return
            held.append(connection)
            if answer is not None:
                connection.recv(65536)
                connection.sendall(answer)
                connection.close()

    threading.Thread(target=serve, daemon=True).start()
    try:
        yield sock.getsockname()[1]
    finally:
        sock.close()
        for connection in held:
            connection.close()


async def failure(url: str, verify: ssl.SSLContext | bool = True) -> str | None:
    async with httpx.AsyncClient(timeout=0.5, trust_env=False, verify=verify) as client:
        try:
            await client.get(url)
        except httpx.HTTPError as error:
            return down.connection_failure(error)
    raise AssertionError("the request did not fail")


@pytest.mark.parametrize(
    ("answer", "scheme", "expected"),
    [
        (b"", "http", down.DROPPED),
        (b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\nabc", "http", down.DROPPED),
        (None, "http", down.TIMED_OUT),
        (b"HTTP/1.1 400 Bad Request\r\n\r\n", "https", down.TLS),
        (b"SSH-2.0-fake\r\n\r\n", "http", None),
    ],
)
async def test_real_failures(answer: bytes | None, scheme: str, expected: str | None) -> None:
    with server(answer) as port:
        assert await failure(f"{scheme}://127.0.0.1:{port}/") == expected


async def test_a_refused_connection_to_a_name_with_two_addresses() -> None:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    assert await failure(f"http://127.0.0.1:{port}/") == down.REFUSED
    assert await failure(f"http://localhost:{port}/") == down.REFUSED


async def test_a_certificate_that_is_not_trusted() -> None:
    authority = trustme.CA()
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    authority.issue_cert("127.0.0.1").configure_cert(context)

    async def handle(reader: Any, writer: Any) -> None:
        writer.close()

    running = await asyncio.start_server(handle, "127.0.0.1", 0, ssl=context)
    async with running:
        port = running.sockets[0].getsockname()[1]
        assert await failure(f"https://127.0.0.1:{port}/") == down.TLS


async def test_a_name_that_is_not_found(monkeypatch: pytest.MonkeyPatch) -> None:
    def not_found(*args: Any, **kwargs: Any) -> Any:
        raise socket.gaierror(socket.EAI_NONAME, "nodename nor servname provided, or not known")

    monkeypatch.setattr(socket, "getaddrinfo", not_found)
    assert await failure("http://shows.example.com/") == down.NAME_NOT_FOUND


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (OSError(errno.ENETUNREACH, "Network is unreachable"), down.UNREACHABLE),
        (OSError(errno.EHOSTUNREACH, "No route to host"), down.UNREACHABLE),
        (OSError(errno.ENETDOWN, "Network is down"), down.UNREACHABLE),
        (OSError(errno.EHOSTDOWN, "Host is down"), down.UNREACHABLE),
        (ConnectionResetError(), down.DROPPED),
        (PermissionError(), None),
    ],
)
def test_causes_of_a_connect_error(error: OSError, expected: str | None) -> None:
    failed = httpx.ConnectError("x")
    failed.__cause__ = ExceptionGroup("several", [error])
    assert down.connection_failure(failed) == expected


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (httpx.ReadError("x"), down.DROPPED),
        (httpx.WriteError("x"), down.DROPPED),
        (httpx.ConnectTimeout("x"), down.TIMED_OUT),
        (httpx.WriteTimeout("x"), down.TIMED_OUT),
        (httpx.PoolTimeout("x"), None),
        (httpx.DecodingError("x"), None),
    ],
)
def test_types_on_and_off_the_list(error: httpx.HTTPError, expected: str | None) -> None:
    assert down.connection_failure(error) == expected
