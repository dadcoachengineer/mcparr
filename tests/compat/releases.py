"""The releases the compat tests run: this checkout's, and older ones taken from their git tags.

An older release is its ``src`` as tagged (``git archive``), run in a child process with the
Python and the packages of this environment: each release in ``OLDER`` asks for the same runtime
packages as this build. Its version is what a small ``dist-info`` beside its source says.

A tag that is missing fails a test where ``CI`` is set, and skips it on a developer's machine.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import subprocess
import sys
import tarfile
import threading
import time
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Final

import httpx
import pytest

ROOT: Final = Path(__file__).resolve().parents[2]
LAUNCHER: Final = Path(__file__).with_name("launcher.py")
OLDER: Final = ("0.5.0", "0.6.3", "0.7.1", "0.9.0")
# Those from before changes: they know no ``writes`` section and no token level.
PRE_WRITES: Final = ("0.5.0", "0.6.3")
# How long a child may take to open its port, to answer or to stop, on a very busy machine.
PATIENCE: Final = 60.0
API_KEY: Final = "fake-api-key-0000"
ORIGIN: Final = "http://localhost:9797"
MODERN: Final = "2026-07-28"


def has_tag(version: str) -> bool:
    command = ["git", "-C", str(ROOT), "rev-parse", "-q", "--verify", f"refs/tags/v{version}"]
    return subprocess.run(command, capture_output=True, check=False).returncode == 0


def need_tag(version: str) -> None:
    if has_tag(version):
        return
    why = f"the git tag v{version} is not in this checkout: git fetch origin tag v{version}"
    if os.environ.get("CI"):
        pytest.fail(why, pytrace=False)
    pytest.skip(why)


@dataclass(frozen=True)
class Release:
    """One version of MCParr, by where its source is."""

    version: str
    source: Path

    def environment(self, **more: str) -> dict[str, str]:
        """Nothing of the developer's environment but what a process needs."""
        kept = {k: v for k, v in os.environ.items() if k in ("PATH", "TMPDIR", "LANG", "HOME")}
        return {
            **kept,
            "PYTHONPATH": str(self.source),
            "PYTHONDONTWRITEBYTECODE": "1",
            "COMPAT_SRC": str(self.source),
            **more,
        }

    def command(self, data_dir: Path, *args: str) -> list[str]:
        return [sys.executable, "-P", str(LAUNCHER), "--data-dir", str(data_dir), *args]

    def run(
        self, data_dir: Path, *args: str, stdin: str = "", **env: str
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            self.command(data_dir, *args),
            env=self.environment(**env),
            input=stdin,
            capture_output=True,
            text=True,
            timeout=PATIENCE,
            check=False,
        )

    @contextlib.contextmanager
    def serve(self, data_dir: Path, **env: str) -> Iterator[Server]:
        """The server process, stopped at the end by its own handle."""
        port_file = data_dir.parent / f"{data_dir.name}.port"
        port_file.unlink(missing_ok=True)
        log = data_dir.parent / f"{data_dir.name}.log"
        with log.open("ab") as out:
            process = subprocess.Popen(
                self.command(data_dir),
                env=self.environment(
                    COMPAT_PORT_FILE=str(port_file), COMPAT_END_WITH_STDIN="1", **env
                ),
                stdin=subprocess.PIPE,
                stdout=out,
                stderr=subprocess.STDOUT,
            )
        try:
            deadline = time.monotonic() + PATIENCE
            while not port_file.exists():
                if process.poll() is not None or time.monotonic() > deadline:
                    raise AssertionError(
                        f"MCParr {self.version} did not start: {log.read_text()[-2000:]}"
                    )
                time.sleep(0.01)
            server = Server(int(port_file.read_text()), log, process.pid)
            try:
                # The port is open before the server has started: the first answer says it has.
                server.http.get("/api/v1/session")
                yield server
            finally:
                server.close()
            # A process that died under the test is a finding, not a pass.
            assert process.poll() is None, log.read_text()[-2000:]
        finally:
            process.terminate()
            try:
                process.wait(PATIENCE)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait(PATIENCE)
            if process.stdin is not None:
                process.stdin.close()


class Server:
    """A running server, asked as a browser and as an MCP client would."""

    def __init__(self, port: int, log: Path, pid: int) -> None:
        self.port = port
        self.pid = pid
        self.log = log
        self.http = httpx.Client(
            base_url=f"http://127.0.0.1:{port}",
            headers={"host": "localhost:9797"},
            timeout=PATIENCE,
            trust_env=False,
        )
        self.session: dict[str, str] = {}

    def close(self) -> None:
        self.http.close()

    # --- the web interface -----------------------------------------------------------------

    def signed_in(self, answer: httpx.Response) -> str:
        """Take the session of an answer to a setup or a login, and return the cookie."""
        assert answer.status_code in (200, 201), answer.text
        cookie = answer.headers["set-cookie"].split(";")[0]
        self.session = {"cookie": cookie, "x-csrf-token": answer.json()["csrf_token"]}
        return cookie

    def login(self, password: str) -> None:
        body = {"username": "admin", "password": password}
        self.signed_in(self.http.post("/api/v1/login", json=body, headers={"origin": ORIGIN}))

    def web(self, method: str, path: str, **body: Any) -> Any:
        answer = self.http.request(
            method,
            f"/api/v1{path}",
            json=body or None,
            headers={"origin": ORIGIN, **self.session},
        )
        assert answer.status_code in (200, 201, 204), f"{method} {path}: {answer.text}"
        return answer.json() if answer.content else None

    # --- MCP -------------------------------------------------------------------------------

    def post(self, token: str, message: Mapping[str, Any], **headers: str) -> httpx.Response:
        return self.http.post(
            "/mcp",
            json=message,
            headers={
                "accept": "application/json, text/event-stream",
                "content-type": "application/json",
                "authorization": f"Bearer {token}",
                **headers,
            },
        )

    def wire(self, token: str, era: str) -> tuple[str, str]:
        """The greeting (``initialize`` or ``server/discover``) and ``tools/list``, as sent."""
        headers: dict[str, str] = {}
        params: dict[str, Any] = {}
        if era == "handshake":
            hello = {
                "protocolVersion": "2025-06-18",
                "capabilities": {},
                "clientInfo": {"name": "test", "version": "1"},
            }
            greeting = self.post(token, _request("initialize", hello))
            assert greeting.status_code == 200, greeting.text
            headers["mcp-session-id"] = greeting.headers["mcp-session-id"]
            done = {"jsonrpc": "2.0", "method": "notifications/initialized"}
            self.post(token, done, **headers)
            listed = self.post(token, _request("tools/list", params), **headers)
        else:
            params = {"_meta": _meta()}
            headers["mcp-protocol-version"] = MODERN
            greeting = self.post(
                token,
                _request("server/discover", params),
                **headers,
                **{"mcp-method": "server/discover"},
            )
            listed = self.post(
                token, _request("tools/list", params), **headers, **{"mcp-method": "tools/list"}
            )
        assert (greeting.status_code, listed.status_code) == (200, 200), listed.text
        return greeting.text, listed.text

    def call(self, token: str, tool: str, **arguments: Any) -> dict[str, Any]:
        """The result of one tool call over a 2026-07-28 request."""
        params = {"name": tool, "arguments": arguments, "_meta": _meta()}
        answer = self.post(
            token,
            _request("tools/call", params),
            **{"mcp-protocol-version": MODERN, "mcp-method": "tools/call", "mcp-name": tool},
        )
        assert answer.status_code == 200, answer.text
        result: dict[str, Any] = message(answer.text)["result"]
        return result

    def refused(self, token: str) -> bool:
        answer = self.post(token, _request("tools/list", {}))
        return answer.status_code == 401

    def await_token(self, token: str) -> None:
        """Wait for the server to take up a token that another process made: 0.5.0 reads it with
        its next look at the files."""
        deadline = time.monotonic() + PATIENCE
        while self.refused(token):
            assert time.monotonic() < deadline, "the token was never taken up"
            time.sleep(0.05)

    def tools(self, token: str) -> set[str]:
        listed = message(self.wire(token, "modern")[1])["result"]["tools"]
        return {tool["name"] for tool in listed}


def _request(method: str, params: Mapping[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": 1, "method": method, "params": params}


def _meta() -> dict[str, Any]:
    return {
        "io.modelcontextprotocol/protocolVersion": MODERN,
        "io.modelcontextprotocol/clientInfo": {"name": "test", "version": "1"},
        "io.modelcontextprotocol/clientCapabilities": {},
    }


def message(text: str) -> dict[str, Any]:
    """The JSON-RPC message of an answer, plain or as an event stream."""
    data = [line[5:] for line in text.splitlines() if line.startswith("data:")]
    found: dict[str, Any] = json.loads(data[-1] if data else text)
    return found


def this_release() -> Release:
    from mcparr import __version__

    return Release(__version__, ROOT / "src")


def older_release(version: str, into: Path) -> Release:
    """The source of the tag ``v<version>``, unpacked into ``into``."""
    need_tag(version)
    archive = ["git", "-C", str(ROOT), "archive", "--format=tar", f"v{version}", "src"]
    packed = subprocess.run(archive, capture_output=True, check=True).stdout
    into.mkdir(parents=True, exist_ok=True)
    with tarfile.open(fileobj=io.BytesIO(packed)) as tar:
        tar.extractall(into, filter="data")
    info = into / "src" / f"mcparr-{version}.dist-info"
    info.mkdir()
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: mcparr\nVersion: {version}\n", encoding="utf-8"
    )
    return Release(version, into / "src")


# --- over stdio -----------------------------------------------------------------------------------


def stdio(release: Release, data: Path, era: str, *calls: tuple[str, dict[str, Any]]) -> list[str]:
    """What ``mcparr --stdio`` writes, one line each in the order of the requests: the greeting,
    ``tools/list`` and the result of each call."""
    if era == "handshake":
        hello = {
            "protocolVersion": "2025-06-18",
            "capabilities": {},
            "clientInfo": {"name": "test", "version": "1"},
        }
        greet, extra = ("initialize", hello), {}
    else:
        greet, extra = ("server/discover", {"_meta": _meta()}), {"_meta": _meta()}
    asked: list[tuple[str, Mapping[str, Any]]] = [greet, ("tools/list", extra)]
    asked += [("tools/call", {"name": n, "arguments": a, **extra}) for n, a in calls]
    lines = [{**_request(method, params), "id": i} for i, (method, params) in enumerate(asked, 1)]
    if era == "handshake":
        lines.insert(1, {"jsonrpc": "2.0", "method": "notifications/initialized"})
    process = subprocess.Popen(
        release.command(data, "--stdio"),
        env=release.environment(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        text=True,
    )
    watchdog = threading.Timer(PATIENCE, process.kill)
    watchdog.start()
    answered: dict[int, str] = {}
    try:
        assert process.stdin is not None
        assert process.stdout is not None
        # One request at a time, so that no call runs beside another and none is cut off.
        for line in lines:
            process.stdin.write(json.dumps(line) + "\n")
            process.stdin.flush()
            while "id" in line and line["id"] not in answered:
                said = process.stdout.readline()
                assert said, f"MCParr {release.version} stopped answering"
                found = json.loads(said)
                if "id" in found:
                    answered[found["id"]] = said
        process.stdin.close()
        process.wait(PATIENCE)
    finally:
        watchdog.cancel()
        process.kill()
        process.wait(PATIENCE)
    return [answered[i] for i in sorted(answered)]


# --- an app to read ----------------------------------------------------------------------------


class Sonarr(ThreadingHTTPServer):
    """A made-up Sonarr on 127.0.0.1. It answers reads, and keeps what tried to change it."""

    def __init__(self) -> None:
        super().__init__(("127.0.0.1", 0), _Answer)
        self.port: int = self.server_address[1]
        self.writes: list[str] = []


class _Answer(BaseHTTPRequestHandler):
    server: Sonarr

    def do_GET(self) -> None:
        path = self.path.split("?")[0]
        body: object = []
        if path == "/api/v3/system/status":
            body = {
                "appName": "Sonarr",
                "instanceName": "Fake Sonarr",
                "version": "4.0.20.3014",
                "startTime": "2030-01-01T00:00:00Z",
            }
        elif path == "/api/v3/queue":
            body = {"page": 1, "pageSize": 20, "totalRecords": 0, "records": []}
        sent = json.dumps(body).encode()
        self.send_response(200 if self.headers["x-api-key"] == API_KEY else 401)
        self.send_header("content-type", "application/json")
        self.send_header("content-length", str(len(sent)))
        self.end_headers()
        self.wfile.write(sent)

    def do_PUT(self) -> None:
        self.server.writes.append(f"{self.command} {self.path}")
        self.send_error(405)

    do_POST = do_DELETE = do_PATCH = do_PUT

    def log_message(self, format: str, *args: object) -> None:
        pass


@contextlib.contextmanager
def fake_sonarr() -> Iterator[Sonarr]:
    server = Sonarr()
    thread = threading.Thread(target=server.serve_forever, kwargs={"poll_interval": 0.02})
    thread.start()
    try:
        yield server
    finally:
        server.shutdown()
        server.server_close()
        thread.join()
