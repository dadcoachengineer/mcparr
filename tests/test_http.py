"""The HTTP port: Host and Origin allowlists, and the bearer token at /mcp (section 8)."""

from __future__ import annotations

import json
import logging
import re
import socket
import time
from collections.abc import AsyncIterator, MutableMapping
from pathlib import Path
from typing import Any, Literal

import anyio
import anyio.lowlevel
import httpx
import httpx2
import pytest
import yaml
from mcp import Client
from mcp.client.streamable_http import streamable_http_client

from mcparr import cli
from mcparr.applog import REFUSAL_LOG_SECONDS
from mcparr.cli import (
    ListenError,
    bind_described,
    listen,
    main,
    serve_http,
    transport_health,
    unreachable_warning,
)
from mcparr.config import Bind, ConfigError, host_without_port, normalized_origin
from mcparr.credentials import (
    CREDENTIAL_FILE,
    CredentialError,
    CredentialFile,
    new_mcp_token,
    open_credential_file,
    read_credential_file,
    save_credential_file,
)
from mcparr.db import Database
from mcparr.health import Health
from mcparr.http import HttpApp
from mcparr.kinds import KINDS
from mcparr.runtime import Runtime, load_runtime
from mcparr.service import McpService
from mcparr.token_watch import TokenWatch
from mcparr.tokens import current_tokens
from mcparr.tools.stack import INSTALL_HEALTH_KEY, check_install

pytestmark = pytest.mark.anyio

INITIALIZE = {
    "jsonrpc": "2.0",
    "id": 1,
    "method": "initialize",
    "params": {
        "protocolVersion": "2025-06-18",
        "capabilities": {},
        "clientInfo": {"name": "test", "version": "1"},
    },
}
MCP_HEADERS = {"accept": "application/json, text/event-stream", "content-type": "application/json"}


def write_config(data_dir: Path, server: dict[str, Any]) -> None:
    (data_dir / "config.yaml").write_text(yaml.safe_dump({"server": server}), encoding="utf-8")


def load(data_dir: Path, env: dict[str, str] | None = None, create: bool = False) -> Runtime:
    return load_runtime(
        data_dir,
        kinds={},
        tools=frozenset({"stack_health"}),
        env=env or {},
        create_credentials=create,
    )


class Harness:
    def __init__(self, data_dir: Path, server: dict[str, Any], *, token: bool = True) -> None:
        self.data_dir = data_dir
        write_config(data_dir, server)
        credentials = open_credential_file(data_dir, create=True)
        self.token: str | None = None
        if token:
            self.token, credentials = new_mcp_token(credentials)
            save_credential_file(data_dir, credentials)
        self.runtime = load(data_dir)
        self.service = McpService(
            runtime=self.runtime, kinds=KINDS, db=Database(data_dir / "mcparr.db"), health=Health()
        )
        self.app = HttpApp(self.service.server, lambda: self.runtime)

    def auth(self) -> dict[str, str]:
        return {"authorization": f"Bearer {self.token}"}


@pytest.fixture
async def harness(tmp_path: Path) -> AsyncIterator[Harness]:
    h = Harness(tmp_path, {"http_transport": {"enabled": True}})
    async with h.app.lifespan():
        yield h


def client(h: Harness, host: str = "localhost:9797") -> httpx.AsyncClient:
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=h.app), base_url=f"http://{host}")


@pytest.mark.parametrize(
    ("header", "host"),
    [
        ("localhost", "localhost"),
        ("localhost:9797", "localhost"),
        ("LOCALHOST:1", "localhost"),
        ("[::1]:9797", "::1"),
        ("[::1]", "::1"),
        ("192.0.2.5:80", "192.0.2.5"),
        ("localhost:", None),
        ("localhost:abc", None),
        ("[::1", None),
        ("a:b:c", None),
        ("user@localhost", None),
        ("", None),
        ("localhost:65535", "localhost"),
        ("localhost:65536", None),
        ("localhost:99999", None),
        ("[::1]:70000", None),
        ("localhost:0", None),
        ("localhost:00000", None),
        ("localhost:1", "localhost"),
        (" localhost:9797\t", "localhost"),
        ("localhost\xa0", None),
        ("\xa0localhost:9797", None),
    ],
)
def test_host_without_port(header: str, host: str | None) -> None:
    assert host_without_port(header) == host


async def test_a_good_request_reaches_mcp(harness: Harness) -> None:
    async with client(harness) as c:
        response = await c.post("/mcp", json=INITIALIZE, headers={**MCP_HEADERS, **harness.auth()})
    assert response.status_code == 200
    assert '"serverInfo"' in response.text


@pytest.mark.parametrize("host", ["evil.example:9797", "127.0.0.1:9797", "localhost.:9797"])
async def test_a_host_off_the_list_is_refused_everywhere(harness: Harness, host: str) -> None:
    async with client(harness, host) as c:
        for path in ["/mcp", "/", "/api/v1/status"]:
            response = await c.post(
                path, json=INITIALIZE, headers={**MCP_HEADERS, **harness.auth()}
            )
            assert response.status_code == 403
            assert response.text == "Host not allowed\n"


@pytest.mark.parametrize(
    "origin",
    ["http://evil.example", "null", "http://localhost:9798", "file://", "http://localhost"],
)
async def test_an_origin_off_the_list_is_refused_with_403(harness: Harness, origin: str) -> None:
    async with client(harness) as c:
        response = await c.post(
            "/mcp", json=INITIALIZE, headers={**MCP_HEADERS, **harness.auth(), "origin": origin}
        )
    assert response.status_code == 403
    assert response.text == "Origin not allowed\n"


async def test_the_servers_own_origin_passes(harness: Harness) -> None:
    async with client(harness) as c:
        response = await c.post(
            "/mcp",
            json=INITIALIZE,
            headers={**MCP_HEADERS, **harness.auth(), "origin": "http://localhost:9797"},
        )
    assert response.status_code == 200


@pytest.mark.parametrize(
    "authorization",
    [None, "Bearer", "Bearer wrong", "Basic dXNlcjpwYXNz", "bearer", "Token x"],
)
async def test_mcp_needs_the_bearer_token(harness: Harness, authorization: str | None) -> None:
    headers = dict(MCP_HEADERS)
    if authorization is not None:
        headers["authorization"] = authorization
    async with client(harness) as c:
        response = await c.post("/mcp", json=INITIALIZE, headers=headers)
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == 'Bearer realm="mcparr"'


async def test_the_scheme_is_case_insensitive(harness: Harness) -> None:
    async with client(harness) as c:
        response = await c.post(
            "/mcp",
            json=INITIALIZE,
            headers={**MCP_HEADERS, "authorization": f"BEARER {harness.token}"},
        )
    assert response.status_code == 200


@pytest.mark.parametrize("path", ["/", "/mcp/", "/mcpx", "/api/v1", "/MCP"])
async def test_other_paths_are_not_found(harness: Harness, path: str) -> None:
    async with client(harness) as c:
        response = await c.get(path, headers=harness.auth())
    assert response.status_code == 404


async def _raw(app: HttpApp, headers: list[tuple[bytes, bytes]]) -> int:
    sent: list[MutableMapping[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": b"", "more_body": False}

    async def send(message: MutableMapping[str, Any]) -> None:
        sent.append(message)

    scope = {"type": "http", "method": "GET", "path": "/mcp", "headers": headers}
    await app(scope, receive, send)
    return int(sent[0]["status"])


async def test_a_missing_or_doubled_host_header_is_refused(harness: Harness) -> None:
    assert await _raw(harness.app, []) == 403
    assert await _raw(harness.app, [(b"host", b"localhost"), (b"host", b"evil.example")]) == 403


async def test_a_doubled_origin_header_is_refused(harness: Harness) -> None:
    origin = (b"origin", b"http://localhost:9797")
    assert await _raw(harness.app, [(b"host", b"localhost"), origin, origin]) == 403


async def test_a_websocket_is_closed(harness: Harness) -> None:
    sent: list[MutableMapping[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return {"type": "websocket.connect"}

    async def send(message: MutableMapping[str, Any]) -> None:
        sent.append(message)

    await harness.app({"type": "websocket", "path": "/mcp", "headers": []}, receive, send)
    assert sent == [{"type": "websocket.close", "code": 1008}]


async def test_a_switched_off_transport_is_not_found(tmp_path: Path) -> None:
    h = Harness(tmp_path, {"http_transport": {"enabled": False}})
    async with h.app.lifespan(), client(h) as c:
        response = await c.post("/mcp", json=INITIALIZE, headers={**MCP_HEADERS, **h.auth()})
    assert response.status_code == 404


async def test_without_a_token_every_client_is_refused(tmp_path: Path) -> None:
    h = Harness(tmp_path, {"http_transport": {"enabled": True}}, token=False)
    async with h.app.lifespan(), client(h) as c:
        response = await c.post(
            "/mcp", json=INITIALIZE, headers={**MCP_HEADERS, "authorization": "Bearer "}
        )
    assert response.status_code == 401
    health = Health()
    transport_health(h.runtime, health, TokenWatch(h.data_dir))
    assert "run `mcparr token`" in health.messages()[0].message


async def test_url_base_and_environment_allowlists(tmp_path: Path) -> None:
    h = Harness(tmp_path, {"http_transport": {"enabled": True}, "url_base": "/mcparr"})
    h.runtime = load(
        tmp_path,
        {
            "MCPARR_ALLOWED_HOSTS": "mcparr.example.com",
            "MCPARR_ALLOWED_ORIGINS": "https://mcparr.example.com",
        },
    )
    headers = {**MCP_HEADERS, **h.auth(), "origin": "https://mcparr.example.com"}
    async with h.app.lifespan():
        async with client(h, "mcparr.example.com") as c:
            assert (await c.post("/mcp", json=INITIALIZE, headers=headers)).status_code == 404
            response = await c.post("/mcparr/mcp", json=INITIALIZE, headers=headers)
            assert response.status_code == 200
        async with client(h) as c:
            response = await c.post("/mcparr/mcp", json=INITIALIZE, headers=headers)
            assert response.status_code == 403


def test_the_token_is_kept_only_as_a_hash(tmp_path: Path) -> None:
    credentials = open_credential_file(tmp_path, create=True)
    token, updated = new_mcp_token(credentials)
    save_credential_file(tmp_path, updated)
    stored = (tmp_path / CREDENTIAL_FILE).read_text()
    assert token not in stored
    reread = read_credential_file(tmp_path / CREDENTIAL_FILE)
    assert reread.mcp_token_matches(token)
    assert not reread.mcp_token_matches(token + "x")
    assert not CredentialFile(b"s" * 32).mcp_token_matches(token)
    assert token not in repr(reread)
    assert reread.install_secret == credentials.install_secret


@pytest.mark.parametrize("value", ["abc", "A" * 64, 5])
def test_an_invalid_token_hash_stops_startup(tmp_path: Path, value: object) -> None:
    path = tmp_path / CREDENTIAL_FILE
    data = {"version": 1, "install_secret": "A" * 43 + "=", "mcp_token_sha256": value}
    path.write_text(json.dumps(data))
    path.chmod(0o600)
    with pytest.raises(CredentialError, match="MCP token hash"):
        read_credential_file(path)


def test_the_token_command_prints_once_and_replaces_the_old_token(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main(["token", "--data-dir", str(tmp_path)], env={}) == 0
    first = capsys.readouterr()
    token = first.out.strip()
    assert len(token) >= 40
    assert "shown once" in first.err
    assert main(["token", "--data-dir", str(tmp_path)], env={}) == 0
    second = capsys.readouterr().out.strip()
    credentials = read_credential_file(tmp_path / CREDENTIAL_FILE)
    assert credentials.mcp_token_matches(second)
    assert not credentials.mcp_token_matches(token)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


async def test_the_server_process_end_to_end(tmp_path: Path) -> None:
    port = _free_port()
    write_config(
        tmp_path,
        {
            "port": port,
            "http_transport": {"enabled": True},
            "allowed_hosts": ["127.0.0.1"],
        },
    )
    open_credential_file(tmp_path, create=True)
    token, credentials = new_mcp_token(open_credential_file(tmp_path, create=False))
    save_credential_file(tmp_path, credentials)
    stop = anyio.Event()
    async with anyio.create_task_group() as group:
        group.start_soon(lambda: serve_http(tmp_path, kinds=KINDS, env={}, stop=stop))
        url = f"http://127.0.0.1:{port}/mcp"
        with anyio.fail_after(30):
            while True:
                try:
                    async with httpx.AsyncClient() as probe:
                        await probe.get(url)
                    break
                except httpx.ConnectError:
                    await anyio.sleep(0.05)
            http = httpx2.AsyncClient(headers={"authorization": f"Bearer {token}"})
            async with http, Client(streamable_http_client(url, http_client=http)) as mcp_client:
                tools = (await mcp_client.list_tools()).tools
                result = await mcp_client.call_tool("stack_health", {})
            async with httpx.AsyncClient() as anonymous:
                refused = await anonymous.post(url, json=INITIALIZE, headers=MCP_HEADERS)
        stop.set()
    assert [t.name for t in tools] == ["stack_health", "stack_find", "stack_timeline"]
    assert result.structured_content is not None
    assert refused.status_code == 401
    db = Database(tmp_path / "mcparr.db")
    assert [e.tool for e in db.recent_activity()] == ["stack_health"]


async def test_the_server_process_checks_its_install_into_the_interface_health(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #319: the install check writes to the health messages System and Status show.
    write_config(tmp_path, {"port": _free_port(), "allowed_hosts": ["127.0.0.1"]})
    open_credential_file(tmp_path, create=True)
    shown: list[Health] = []
    checked: list[Health] = []
    done = anyio.Event()
    real_state = cli.web_state

    def state(*args: Any, **kwargs: Any) -> Any:
        shown.append(args[3])
        return real_state(*args, **kwargs)

    async def check(health: Health) -> None:
        await check_install(health, lambda: "99.0.1")
        checked.append(health)
        done.set()

    monkeypatch.setattr(cli, "web_state", state)
    monkeypatch.setattr(cli, "check_install", check)
    stop = anyio.Event()
    async with anyio.create_task_group() as group:
        group.start_soon(lambda: serve_http(tmp_path, kinds=KINDS, env={}, stop=stop))
        with anyio.fail_after(30):
            await done.wait()
        stop.set()
    assert len(shown) == 1
    assert checked[0] is shown[0]
    assert INSTALL_HEALTH_KEY in [m.key for m in shown[0].messages()]


async def test_the_environment_bind_is_where_the_server_listens(tmp_path: Path) -> None:
    port = _free_port()
    # 192.0.2.1 is no address of this machine: the server can only listen where MCPARR_BIND says.
    write_config(tmp_path, {"port": port, "bind": "192.0.2.1", "allowed_hosts": ["127.0.0.1"]})
    open_credential_file(tmp_path, create=True)
    stop = anyio.Event()
    env = {"MCPARR_BIND": "127.0.0.1"}
    async with anyio.create_task_group() as group:
        group.start_soon(lambda: serve_http(tmp_path, kinds=KINDS, env=env, stop=stop))
        with anyio.fail_after(30):
            while True:
                try:
                    async with httpx.AsyncClient() as probe:
                        answer = await probe.get(f"http://127.0.0.1:{port}/api/v1/auth/state")
                    break
                except httpx.ConnectError:
                    await anyio.sleep(0.05)
        stop.set()
    assert answer.status_code < 500
    # The startup line says which addresses in words: the log would blank the address (#12).
    lines = [r.message for r in Database(tmp_path / "mcparr.db").logs_after(0)]
    assert f"serving on port {port} (IPv4 loopback only, from MCPARR_BIND)" in "\n".join(lines)
    assert not any("REDACTED" in line for line in lines if "serving on" in line)


def test_a_port_in_use_ends_the_start_with_one_line(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # #12: not an ExceptionGroup traceback from inside uvicorn's task group.
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        write_config(tmp_path, {"port": port})
        assert main(["--data-dir", str(tmp_path)], env={}) == 2
    err = capsys.readouterr().err
    # Before the log is opened: no database, so no log row, is left behind.
    assert not (tmp_path / "mcparr.db").exists()
    assert err.startswith(f"mcparr: cannot listen on 127.0.0.1 port {port}: ")
    assert err.count("\n") == 1
    assert "Traceback" not in err


@pytest.mark.parametrize(
    ("value", "source", "expected"),
    [
        ("0.0.0.0", "environment", "every IPv4 address, from MCPARR_BIND"),  # noqa: S104 - a value
        ("::", "config", "every IPv6 address, from server.bind"),
        ("127.0.0.1", "default", "IPv4 loopback only, from the default"),
        ("::1", "config", "IPv6 loopback only, from server.bind"),
        ("192.0.2.10", "config", "one IPv4 address, from server.bind"),
        ("2001:db8::10", "environment", "one IPv6 address, from MCPARR_BIND"),
    ],
)
def test_the_bind_in_words(
    value: str, source: Literal["default", "config", "environment"], expected: str
) -> None:
    assert bind_described(Bind(value, source)) == expected


def test_listen_opens_an_ipv6_socket_for_an_ipv6_address() -> None:
    try:
        with socket.socket(socket.AF_INET6) as probe:
            probe.bind(("::1", 0))
    except OSError:
        pytest.skip("this machine has no IPv6 loopback")
    with listen("::1", 0) as sock:
        assert sock.family == socket.AF_INET6
        # IPv6 only, as asyncio made it when uvicorn bound the port: an IPv4 client of ``::``
        # would arrive as ::ffff:a.b.c.d and miss an IPv4 trusted proxy (#12).
        assert sock.getsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY) == 1


def test_a_quick_restart_can_reuse_the_port() -> None:
    with listen("127.0.0.1", 0) as sock:
        assert sock.getsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR) != 0


def test_a_socket_that_cannot_be_made_is_a_listen_error(monkeypatch: pytest.MonkeyPatch) -> None:
    # An IPv6 bind on a host without IPv6: not "data directory ...: OSError" from main.
    def refuse(*args: object) -> socket.socket:
        raise OSError(97, "Address family not supported by protocol")

    monkeypatch.setattr(socket, "socket", refuse)
    with pytest.raises(ListenError, match="cannot listen on :: port 9797: Address family"):
        listen("::", 9797)


def test_the_listen_error_is_one_line_whatever_the_scope(monkeypatch: pytest.MonkeyPatch) -> None:
    def refuse(*args: object) -> socket.socket:
        raise OSError(99, "Cannot assign requested address")

    monkeypatch.setattr(socket, "socket", refuse)
    with pytest.raises(ListenError) as raised:
        listen("2001:db8::1%eth\n0", 9797)
    assert "\n" not in str(raised.value)
    assert "2001:db8::1%eth\\x0a0" in str(raised.value)


def test_a_scoped_ipv6_bind_keeps_its_interface(monkeypatch: pytest.MonkeyPatch) -> None:
    # Resolved as asyncio did: a plain (address, port) pair would bind scope 0, and a scoped
    # address that started when uvicorn opened the port would fail to start (#12).
    index = socket.if_nameindex()[0][0]
    bound: list[object] = []

    class Recording:
        def __init__(self, *args: object) -> None:
            pass

        def setsockopt(self, *args: object) -> None:
            pass

        def bind(self, address: object) -> None:
            bound.append(address)

        def listen(self) -> None:
            pass

    monkeypatch.setattr(socket, "socket", Recording)
    # A numeric scope: glibc turns a scope name into an index only on a link-local address.
    listen(f"2001:db8::1%{index}", 9797)
    assert bound == [("2001:db8::1", 9797, 0, index)]


def test_a_scope_the_socket_module_refuses_is_a_listen_error() -> None:
    # A NUL in the scope passes ipaddress; the address then fails to resolve or to bind.
    with pytest.raises(ListenError, match="cannot listen on 2001:db8::1%x\\\\x00 port 0"):
        listen("2001:db8::1%x\0", 0)


def test_a_second_start_cannot_take_a_port_the_first_has_bound() -> None:
    # The first socket listens at once: with address reuse, two sockets that only bind can share
    # a port on Linux, and the second start would fail later, inside uvicorn.
    with listen("127.0.0.1", 0) as first:
        port = first.getsockname()[1]
        # Listening already: a socket that is only bound refuses a connection.
        socket.create_connection(("127.0.0.1", port), timeout=5).close()
        with pytest.raises(ListenError, match=re.escape(f"on 127.0.0.1 port {port}: ")):
            listen("127.0.0.1", port).close()


def test_an_os_error_with_no_reason_is_named_by_its_class(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(*args: object) -> socket.socket:
        raise PermissionError

    monkeypatch.setattr(socket, "socket", refuse)
    with pytest.raises(ListenError, match=r"port 9797: PermissionError$"):
        listen("127.0.0.1", 9797)


def test_a_wide_character_in_the_scope_is_escaped_unambiguously(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def refuse(*args: object) -> socket.socket:
        raise OSError(99, "Cannot assign requested address")

    monkeypatch.setattr(socket, "socket", refuse)
    with pytest.raises(ListenError) as raised:
        listen("2001:db8::1%a\u202eb", 9797)
    assert "2001:db8::1%a\\u202eb port" in str(raised.value)


def test_a_scope_the_idna_codec_refuses_is_a_listen_error() -> None:
    # A scope label longer than IDNA allows raises a UnicodeError, a ValueError, not an OSError.
    with pytest.raises(ListenError, match=r"port 0: the scope is not a usable interface name$"):
        listen("2001:db8::1%" + "x" * 300, 0)


def test_an_address_that_does_not_resolve_is_a_listen_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def unresolved(*args: object) -> object:
        raise socket.gaierror(8, "nodename nor servname provided, or not known")

    monkeypatch.setattr(socket, "getaddrinfo", unresolved)
    with pytest.raises(ListenError, match="port 9797: nodename nor servname"):
        listen("2001:db8::1", 9797)


@pytest.mark.parametrize(
    ("server", "env", "warned"),
    [
        ({}, {"MCPARR_BIND": "0.0.0.0"}, "IPv4"),  # noqa: S104 - a value
        ({}, {"MCPARR_BIND": "::"}, "IPv6"),
        ({"bind": "0.0.0.0"}, {}, "IPv4"),  # noqa: S104 - a value
        ({"bind": "0.0.0.0"}, {"MCPARR_BIND": "127.0.0.1"}, None),  # noqa: S104 - a value
        ({}, {"MCPARR_BIND": "0.0.0.0", "MCPARR_ALLOWED_HOSTS": "mcparr.example.com"}, None),  # noqa: S104
        ({"bind": "::", "allowed_hosts": ["mcparr.example.com"]}, {}, None),
        ({}, {}, None),
    ],
)
def test_a_server_on_every_address_that_answers_only_localhost_says_so(
    tmp_path: Path, server: dict[str, Any], env: dict[str, str], warned: str | None
) -> None:
    write_config(tmp_path, server)
    warning = unreachable_warning(load(tmp_path, env=env, create=True))
    if warned is None:
        assert warning is None
    else:
        assert warning is not None
        assert warning.startswith(f"bound to every {warned} address, ")
        assert "MCPARR_ALLOWED_HOSTS" in warning


def test_a_bad_environment_bind_stops_startup(tmp_path: Path) -> None:
    write_config(tmp_path, {})
    with pytest.raises(ConfigError, match="MCPARR_BIND"):
        load(tmp_path, env={"MCPARR_BIND": "localhost"}, create=True)


async def test_the_url_base_stays_as_it_was_at_start_until_a_restart(tmp_path: Path) -> None:
    h = Harness(tmp_path, {"http_transport": {"enabled": True}, "url_base": "/mcparr"})
    write_config(tmp_path, {"http_transport": {"enabled": True}, "url_base": "/moved"})
    h.runtime = load(tmp_path)
    assert h.runtime.config.server.url_base == "/moved"
    headers = {**MCP_HEADERS, **h.auth()}
    async with h.app.lifespan(), client(h) as c:
        kept = await c.post("/mcparr/mcp", json=INITIALIZE, headers=headers)
        moved = await c.post("/moved/mcp", json=INITIALIZE, headers=headers)
    assert kept.status_code == 200
    assert moved.status_code == 404


async def test_the_server_process_applies_a_reload(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import logging

    from mcparr import cli
    from mcparr.applog import LOGGER_NAME

    port = _free_port()
    server: dict[str, Any] = {"port": port, "allowed_hosts": ["127.0.0.1"], "log_level": "info"}
    write_config(tmp_path, server)
    checked: list[str] = []

    def spy(runtime: Runtime, health: Health, watch: TokenWatch) -> None:
        checked.append(runtime.config.server.log_level)
        transport_health(runtime, health, watch)

    monkeypatch.setattr(cli, "transport_health", spy)
    logger = logging.getLogger(LOGGER_NAME)
    previous = logger.level
    stop = anyio.Event()
    try:
        async with anyio.create_task_group() as group:
            group.start_soon(lambda: serve_http(tmp_path, kinds=KINDS, env={}, stop=stop))
            with anyio.fail_after(30):
                while not checked:
                    await anyio.sleep(0.05)
                assert logger.level == logging.INFO
                write_config(tmp_path, {**server, "log_level": "debug"})
                while logger.level != logging.DEBUG or "debug" not in checked:
                    await anyio.sleep(0.05)
            stop.set()
    finally:
        logger.setLevel(previous)
    assert checked == ["info", "debug"]


async def test_the_server_process_exports_its_logs(tmp_path: Path) -> None:
    from syslog_collector import tcp_collector, until

    from mcparr.db import Database

    port = _free_port()
    async with tcp_collector() as collected:
        destination = {"name": "collector", "host": "127.0.0.1", "port": collected.port}
        (tmp_path / "config.yaml").write_text(
            yaml.safe_dump(
                {
                    "server": {"port": port, "allowed_hosts": ["127.0.0.1"]},
                    "log_export": [{**destination, "transport": "tcp"}],
                }
            ),
            encoding="utf-8",
        )
        stop = anyio.Event()
        async with anyio.create_task_group() as group:
            group.start_soon(lambda: serve_http(tmp_path, kinds=KINDS, env={}, stop=stop))
            # Opened only once the server has made it, so the data directory is the server's.
            await until(lambda: (tmp_path / "mcparr.db").exists(), 30)
            db = Database(tmp_path / "mcparr.db")
            # The exporter sets its app-stream cursor to the newest entry when it starts, so an
            # entry written before then would be skipped.
            await until(lambda: "app" in db.export_cursors("collector"), 30)
            # Stamped now: an older entry could be pruned, by the prune the server runs at start,
            # before it is exported.
            db.add_log(
                time=time.time(),
                level="info",
                logger="mcparr.test",
                process="stdio-9",
                message="exported",
            )
            await until(lambda: b"exported" in collected.data, 30)
            stop.set()
    assert b" mcparr stdio-9 app - " in collected.data


async def test_refusals_are_logged_once_a_minute_with_a_count_of_the_rest(
    harness: Harness, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    # #12: anyone who can reach the port can be refused, and each log line is a database row.
    from mcparr import http

    now = [1000.0]
    wrong = {"authorization": "Bearer fake-wrong-0000"}
    monkeypatch.setattr(harness.app, "_refused", http._RefusalLog(lambda: now[0]))
    caplog.set_level(logging.WARNING, logger="mcparr.http")
    async with client(harness, "evil.example") as c:
        for _ in range(50):
            assert (await c.get("/")).status_code == 403
        now[0] += REFUSAL_LOG_SECONDS - 1
        assert (await c.get("/")).status_code == 403
        async with client(harness) as ok:
            for _ in range(3):
                assert (
                    await ok.post("/mcp", json=INITIALIZE, headers={**MCP_HEADERS, **wrong})
                ).status_code == 401
        now[0] += 1
        assert (await c.get("/")).status_code == 403
    lines = [r.getMessage() for r in caplog.records if r.name == "mcparr.http"]
    assert lines == [
        "request refused: Host not on the allowlist",
        "request refused: bearer token missing or wrong",
        "request refused: Host not on the allowlist (and 50 more since the last such line)",
    ]


async def test_a_token_padded_with_a_no_break_space_is_refused(harness: Harness) -> None:
    # #12: only the spaces and tabs HTTP allows around a value are trimmed.
    async with client(harness) as c:
        padded = [
            *((k.encode(), v.encode()) for k, v in MCP_HEADERS.items()),
            (b"authorization", f"Bearer {harness.token}\xa0".encode("latin-1")),
        ]
        refused = await c.post("/mcp", json=INITIALIZE, headers=padded)
        spaced = {"authorization": f"Bearer {harness.token} \t"}
        accepted = await c.post("/mcp", json=INITIALIZE, headers={**MCP_HEADERS, **spaced})
    assert refused.status_code == 401
    assert accepted.status_code == 200


# The longest a test waits for a stream that must end: only a hang reaches it. And how many chunks
# a stream that must go on is watched for.
HANG_GUARD_SECONDS = 30
WATCHED_CHUNKS = 30


class _Streaming:
    """Stands in for the MCP session manager: an event stream that sends a chunk at every turn
    until it is cancelled, as a client's open stream carries notifications and pings."""

    def __init__(self) -> None:
        self.chunks = 0

    async def handle_request(self, scope: Any, receive: Any, send: Any) -> None:
        await send({"type": "http.response.start", "status": 200, "headers": []})
        while True:
            self.chunks += 1
            await send({"type": "http.response.body", "body": b"event\n", "more_body": True})
            await anyio.sleep(0.01)


async def _open_stream(
    harness: Harness, change: Any, *, after: int = 3, ends: bool = True, slow: bool = False
) -> list[MutableMapping[str, Any]]:
    """Run a stream on ``harness``'s app, call ``change`` once ``after`` chunks are out, and
    return what reached the client by the time the app returns. With ``ends``, the app must
    return by itself, its handler stopped at the next chunk. Without it, the stream is watched
    for ``WATCHED_CHUNKS`` chunks and then stopped. Neither waits a set time: the only clock is
    a guard against a hang, so a stall of the machine cannot end the stream the test is
    watching. With ``slow``, the client's send yields first, as a send waiting on a slow reader
    does."""
    fake = _Streaming()
    harness.app.manager = fake  # type: ignore[assignment]
    sent: list[MutableMapping[str, Any]] = []
    guard = anyio.CancelScope(deadline=anyio.current_time() + HANG_GUARD_SECONDS)

    async def receive() -> dict[str, Any]:
        await anyio.sleep_forever()
        raise AssertionError  # pragma: no cover

    async def send(message: MutableMapping[str, Any]) -> None:
        if slow:
            await anyio.lowlevel.checkpoint()
        sent.append(message)
        if fake.chunks == after:
            change()
        if not ends and fake.chunks >= WATCHED_CHUNKS:
            guard.cancel()

    headers = [(b"host", b"localhost:9797"), (b"authorization", f"Bearer {harness.token}".encode())]
    scope = {"type": "http", "method": "GET", "path": "/mcp", "headers": headers}
    with guard:
        await harness.app(scope, receive, send)
    if ends:
        assert not guard.cancelled_caught, "the stream was not ended"
        assert fake.chunks == after + 1, "the handler went on after the stream ended"
    return sent


def _rotate(harness: Harness) -> None:
    _, credentials = new_mcp_token(open_credential_file(harness.data_dir, create=False))
    save_credential_file(harness.data_dir, credentials)
    harness.runtime = load(harness.data_dir)


@pytest.mark.parametrize("slow", [False, True])
async def test_an_open_stream_ends_when_its_token_is_replaced(harness: Harness, slow: bool) -> None:
    # #12: a stream opened before a rotation does not go on serving the old token. Its last
    # message reaches the client even when the send yields (it is sent before the cancel).
    sent = await _open_stream(harness, lambda: _rotate(harness), slow=slow)
    bodies = [m for m in sent if m["type"] == "http.response.body"]
    assert [m["body"] for m in bodies] == [b"event\n"] * 3 + [b""]
    assert bodies[-1]["more_body"] is False


async def test_an_open_stream_ends_when_the_transport_is_switched_off(
    harness: Harness, tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    def switch_off() -> None:
        write_config(tmp_path, {"http_transport": {"enabled": False}})
        harness.runtime = load(tmp_path)

    caplog.set_level(logging.WARNING, logger="mcparr.http")
    sent = await _open_stream(harness, switch_off)
    assert sent[-1] == {"type": "http.response.body", "body": b"", "more_body": False}
    lines = [r.getMessage() for r in caplog.records if r.name == "mcparr.http"]
    assert lines == ["request refused: MCP transport switched off while a response was open"]


async def test_an_open_stream_goes_on_while_its_token_stands(harness: Harness) -> None:
    sent = await _open_stream(harness, lambda: None, ends=False)
    assert len([m for m in sent if m["type"] == "http.response.body"]) > 20
    assert all(m.get("more_body", True) for m in sent)


async def test_a_token_replaced_before_the_response_starts_gets_401(harness: Harness) -> None:
    # Let in under one token, answered after another replaced it: refused, nothing streamed.
    fake = _Streaming()
    harness.app.manager = fake  # type: ignore[assignment]
    sent: list[MutableMapping[str, Any]] = []

    async def receive() -> dict[str, Any]:
        await anyio.sleep_forever()
        raise AssertionError  # pragma: no cover

    async def send(message: MutableMapping[str, Any]) -> None:
        sent.append(message)

    headers = [(b"host", b"localhost:9797"), (b"authorization", f"Bearer {harness.token}".encode())]
    scope = {"type": "http", "method": "GET", "path": "/mcp", "headers": headers}
    admitted = current_tokens(harness.data_dir).tokens[0]
    _rotate(harness)
    with anyio.move_on_after(2) as timer:
        await harness.app._serve_mcp(scope, receive, send, admitted)
    assert not timer.cancelled_caught
    assert sent[0]["status"] == 401
    assert (b"www-authenticate", b'Bearer realm="mcparr"') in sent[0]["headers"]
    assert [m["type"] for m in sent] == ["http.response.start", "http.response.body"]


async def test_a_transport_switched_off_before_the_response_starts_gets_404(
    harness: Harness,
) -> None:
    harness.app.manager = _Streaming()  # type: ignore[assignment]
    sent: list[MutableMapping[str, Any]] = []

    async def receive() -> dict[str, Any]:
        await anyio.sleep_forever()
        raise AssertionError  # pragma: no cover

    async def send(message: MutableMapping[str, Any]) -> None:
        sent.append(message)

    headers = [(b"host", b"localhost:9797"), (b"authorization", f"Bearer {harness.token}".encode())]
    scope = {"type": "http", "method": "GET", "path": "/mcp", "headers": headers}
    admitted = current_tokens(harness.data_dir).tokens[0]
    write_config(harness.data_dir, {"http_transport": {"enabled": False}})
    harness.runtime = load(harness.data_dir)
    with anyio.move_on_after(2) as timer:
        await harness.app._serve_mcp(scope, receive, send, admitted)
    assert not timer.cancelled_caught
    assert sent[0]["status"] == 404


def test_the_sdks_event_streams_ping_every_15_seconds() -> None:
    # docs/web-interface.md and the CHANGELOG say a stream under a replaced token ends within 15 s.
    from sse_starlette import EventSourceResponse

    assert EventSourceResponse.DEFAULT_PING_INTERVAL == 15


@pytest.mark.parametrize(
    "origin",
    [
        "http://localhost:9797\xa0",
        "\xa0http://localhost:9797",
        "http://\xa0localhost:9797",
        "http://localhost\xa0:9797",
    ],
)
def test_an_origin_padded_with_other_space_is_not_one(origin: str) -> None:
    # #12: only the spaces and tabs HTTP allows around a value are trimmed.
    assert normalized_origin(origin) is None
    assert normalized_origin(" http://localhost:9797\t") == "http://localhost:9797"


async def test_startup_logs_the_unreachable_warning_for_an_open_bind(tmp_path: Path) -> None:
    port = _free_port()
    write_config(tmp_path, {"port": port, "bind": "0.0.0.0"})  # noqa: S104 - the case under test
    open_credential_file(tmp_path, create=True)
    stop = anyio.Event()
    async with anyio.create_task_group() as group:
        group.start_soon(lambda: serve_http(tmp_path, kinds=KINDS, env={}, stop=stop))
        with anyio.fail_after(30):
            while True:
                try:
                    async with httpx.AsyncClient() as probe:
                        await probe.get(f"http://127.0.0.1:{port}/api/v1/auth/state")
                    break
                except httpx.ConnectError:
                    await anyio.sleep(0.05)
        stop.set()
    warnings = [
        r for r in Database(tmp_path / "mcparr.db").logs_after(0) if "bound to" in r.message
    ]
    assert [r.message for r in warnings] == [
        "bound to every IPv4 address, but the Host allowlist holds only localhost: set "
        "server.allowed_hosts or MCPARR_ALLOWED_HOSTS to reach MCParr by another name"
    ]
    assert [r.level for r in warnings] == ["warning"]


def test_a_scoped_ipv6_bind_is_accepted_and_described(tmp_path: Path) -> None:
    write_config(tmp_path, {"bind": "2001:db8::1%eth0"})
    runtime = load(tmp_path, create=True)
    assert runtime.bind == Bind("2001:db8::1%eth0", "config")
    assert bind_described(runtime.bind) == "one IPv6 address, from server.bind"
    assert unreachable_warning(runtime) is None
    from_env = load(tmp_path, env={"MCPARR_BIND": "2001:db8::1%eth0"}, create=True)
    assert from_env.bind == Bind("2001:db8::1%eth0", "environment")
    assert bind_described(from_env.bind) == "one IPv6 address, from MCPARR_BIND"


def test_a_bracketed_scoped_bind_is_refused_with_a_clear_message(tmp_path: Path) -> None:
    write_config(tmp_path, {"bind": "[2001:db8::1%eth0]"})
    with pytest.raises(ConfigError, match="bind must be an IP address"):
        load(tmp_path, create=True)
    write_config(tmp_path, {})
    with pytest.raises(ConfigError, match="MCPARR_BIND"):
        load(tmp_path, env={"MCPARR_BIND": "[2001:db8::1%eth0]"}, create=True)


MODERN = "2026-07-28"


async def _call_over_http(
    h: Harness,
    peer: str,
    tool: str = "stack_health",
    arguments: Any = None,
    *,
    era: Literal["handshake", "modern"] = "handshake",
    forwarded: str | None = None,
) -> str:
    """Call ``tool`` with ``arguments`` at /mcp from ``peer``, with ``forwarded`` as
    X-Forwarded-For on every request, and return the tools/call response's body. A handshake-era
    call opens a session first; a 2026-07-28 one is a single POST that carries its client's details
    in ``_meta``."""
    transport = httpx.ASGITransport(app=h.app, client=(peer, 50000))
    sent = {**MCP_HEADERS, **h.auth()}
    if forwarded is not None:
        sent["x-forwarded-for"] = forwarded
    params: dict[str, Any] = {"name": tool, "arguments": arguments or {}}
    async with httpx.AsyncClient(transport=transport, base_url="http://localhost:9797") as c:
        if era == "modern":
            sent.update(
                {"mcp-protocol-version": MODERN, "mcp-method": "tools/call", "mcp-name": tool}
            )
            params["_meta"] = {
                "io.modelcontextprotocol/protocolVersion": MODERN,
                "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
                "io.modelcontextprotocol/clientCapabilities": {},
            }
        else:
            started = await c.post("/mcp", json=INITIALIZE, headers=sent)
            assert started.status_code == 200
            sent["mcp-session-id"] = started.headers["mcp-session-id"]
            initialized = {"jsonrpc": "2.0", "method": "notifications/initialized"}
            assert (await c.post("/mcp", json=initialized, headers=sent)).status_code == 202
        call = {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": params}
        response = await c.post("/mcp", json=call, headers=sent)
    assert response.status_code == 200, response.text
    assert ("mcp-session-id" in response.headers) == (era == "handshake")
    assert '"isError":false' in response.text.replace(" ", ""), response.text
    return response.text


def _recorded(h: Harness) -> tuple[str | None, str | None]:
    entry = Database(h.data_dir / "mcparr.db").recent_activity()[0]
    return entry.transport, entry.address


@pytest.fixture
async def proxied(tmp_path: Path) -> AsyncIterator[Harness]:
    h = Harness(
        tmp_path, {"http_transport": {"enabled": True}, "trusted_proxies": ["192.0.2.0/28"]}
    )
    async with h.app.lifespan():
        yield h


async def test_an_http_call_records_http_and_the_peer_address(harness: Harness) -> None:
    # #324: without trusted proxies, X-Forwarded-For is never read.
    await _call_over_http(harness, "198.51.100.20", forwarded="203.0.113.5")
    assert _recorded(harness) == ("http", "198.51.100.20")


async def test_a_mapped_peer_is_recorded_as_its_ipv4_address(harness: Harness) -> None:
    await _call_over_http(harness, "::ffff:198.51.100.20")
    assert _recorded(harness) == ("http", "198.51.100.20")


@pytest.mark.parametrize("era", ["handshake", "modern"])
async def test_behind_a_trusted_proxy_the_forwarded_client_is_recorded(
    proxied: Harness, era: Literal["handshake", "modern"]
) -> None:
    # Both protocol eras hand the call its HTTP request: a session's, or the single POST's.
    forwarded = "203.0.113.5, 192.0.2.3"
    await _call_over_http(proxied, "192.0.2.9", era=era, forwarded=forwarded)
    assert _recorded(proxied) == ("http", "203.0.113.5")


async def test_an_untrusted_peer_s_forwarded_for_is_ignored(proxied: Harness) -> None:
    await _call_over_http(proxied, "198.51.100.20", forwarded="203.0.113.5")
    assert _recorded(proxied) == ("http", "198.51.100.20")


@pytest.mark.parametrize(
    ("forwarded", "recorded"),
    [
        # The client wrote the first entry; the proxy appended the address it saw.
        ("203.0.113.66, 198.51.100.1", "198.51.100.1"),
        ("not-an-address", "192.0.2.9"),
        ("198.51.100.1, 192.0.2.5:4711", "192.0.2.9"),
        ("", "192.0.2.9"),
        # A zone is free text, so it is not kept.
        ("2001:db8::5%<b>zone", "2001:db8::5"),
    ],
)
async def test_a_malformed_or_spoofed_forwarded_for_is_not_believed(
    proxied: Harness, forwarded: str, recorded: str
) -> None:
    await _call_over_http(proxied, "192.0.2.9", forwarded=forwarded)
    assert _recorded(proxied) == ("http", recorded)


async def test_no_tool_returns_the_client_address(proxied: Harness) -> None:
    # #324: Activity, with the address, is shown in the web interface only.
    forwarded = "203.0.113.5"
    await _call_over_http(proxied, "192.0.2.9", forwarded=forwarded)
    offered = {spec.name for spec in proxied.service.offered()}
    calls = {"stack_health": {}, "stack_find": {"title": "Example"}, "stack_timeline": {}}
    assert offered == set(calls)
    for tool, arguments in calls.items():
        text = await _call_over_http(proxied, "192.0.2.9", tool, arguments, forwarded=forwarded)
        assert "203.0.113.5" not in text
        assert "192.0.2.9" not in text
    assert _recorded(proxied) == ("http", "203.0.113.5")
