"""Docker: four reads through a socket proxy (R1), no environment or host details (R4), and logs
only for allowed containers, redacted and fenced (R5)."""

from __future__ import annotations

import struct
import threading
import tracemalloc
from typing import Any

import httpx
import pytest
from kind_harness import call, dumped
from pydantic import ValidationError

from mcparr.kinds import KINDS, common
from mcparr.kinds import docker as dk
from mcparr.kinds.docker import DOCKER, REQUESTS
from mcparr.outbound.client import ServiceClient, ServiceError
from mcparr.outbound.rules import RequestNotAllowed
from mcparr.safety.redact import REDACTED, HeldSecrets, holding, redact
from mcparr.service import MAX_RESULT_BYTES, _answer_size
from mcparr.tools.fit import fit
from mcparr.tools.registry import ToolError

pytestmark = pytest.mark.anyio

BASE = "http://192.0.2.10:2375"
LIST = "/containers/json"
SECRETS = (
    "fake-password-0000",
    "fake-token-0000",
    "$apr1$fake",
    "/srv/private-path",
    "203.0.113.9",
    "PASSWORD",
    "traefik",
    "entrypoint.sh",
)


def summary(name: str, state: str, **extra: Any) -> dict[str, Any]:
    return {
        "Id": "0123456789ab" * 5 + "cdef",
        "Names": [f"/{name}"],
        "Image": "example/app:1.0",
        "Command": "/entrypoint.sh --token fake-token-0000",
        "Created": 1_765_880_000,
        "Ports": [
            {"IP": "203.0.113.9", "PrivatePort": 8080, "PublicPort": 18080, "Type": "tcp"},
            {"PrivatePort": 9090, "Type": "udp"},
        ],
        "Labels": {
            "com.docker.compose.project": "media",
            "com.docker.compose.service": name,
            "traefik.http.middlewares.auth.basicauth.users": "admin:$apr1$fake",
        },
        "State": state,
        "Status": "Up 3 hours" if state == "running" else "Exited (1) 2 hours ago",
        "Mounts": [{"Source": "/srv/private-path", "Destination": "/data"}],
        **extra,
    }


LISTED = [
    summary("web", "running"),
    summary("db", "exited"),
    summary("cache", "running"),
]


def inspection(name: str = "web", *, tty: bool = False, **state: Any) -> dict[str, Any]:
    return {
        "Id": "0123456789ab" * 5 + "cdef",
        "Name": f"/{name}",
        "Path": "/entrypoint.sh",
        "Args": ["--token", "fake-token-0000"],
        "RestartCount": 2,
        "State": {
            "Status": "running",
            "Running": True,
            "OOMKilled": False,
            "ExitCode": 0,
            "Error": "",
            "StartedAt": "2026-12-16T09:00:00.123456789Z",
            "FinishedAt": "0001-01-01T00:00:00Z",
            "Health": {
                "Status": "unhealthy",
                "FailingStreak": 3,
                "Log": [
                    {
                        "Start": "2026-12-16T09:59:00Z",
                        "End": f"2026-12-16T09:5{n}:01Z",
                        "ExitCode": 1,
                        "Output": f"check {n} failed: password=fake-password-0000",
                    }
                    for n in range(5)
                ],
            },
            **state,
        },
        "HostConfig": {
            "RestartPolicy": {"Name": "unless-stopped"},
            "Binds": ["/srv/private-path:/data"],
        },
        "Config": {
            "Image": "example/app:1.0",
            "Tty": tty,
            "Env": ["PASSWORD=fake-password-0000"],
            "Cmd": ["--token", "fake-token-0000"],
            "Entrypoint": ["/entrypoint.sh"],
            "Labels": {
                "com.docker.compose.project": "media",
                "com.docker.compose.service": name,
                "traefik.enable": "true",
            },
        },
        "Mounts": [
            {"Type": "bind", "Source": "/srv/private-path", "Destination": "/data", "RW": False},
            {"Type": "volume", "Source": "/var/lib/docker/x", "Destination": "/config", "RW": True},
        ],
        "NetworkSettings": {"Networks": {"media_default": {"IPAddress": "203.0.113.9"}}},
    }


def frame(stream: int, payload: bytes) -> bytes:
    return struct.pack(">BxxxI", stream, len(payload)) + payload


MUXED = (
    frame(1, b"2026-12-16T10:00:00.123456789Z started\n")
    + frame(2, b"2026-12-16T10:00:01Z warning: password=fake-password-0000\n")
    + frame(1, b"2026-12-16T10:00:02Z done\n")
)


# --- the request list (R1) -----------------------------------------------------------------------


def test_the_request_list_is_four_reads() -> None:
    assert [(r.method, r.path, dict(r.fixed_query), r.free_query) for r in REQUESTS.rules] == [
        ("GET", "/version", {}, frozenset()),
        ("GET", "/containers/json", {"all": "true"}, frozenset()),
        ("GET", "/containers/{name}/json", {}, frozenset()),
        (
            "GET",
            "/containers/{name}/logs",
            {"stdout": "true", "stderr": "true", "timestamps": "true"},
            frozenset({"tail", "since"}),
        ),
    ]


@pytest.mark.parametrize(
    "target",
    [
        "/containers/web/logs?stdout=true&stderr=true&timestamps=true&tail=5&until=1",
        "/containers/web/logs?stdout=true&stderr=true&timestamps=true&tail=5&follow=true",
        "/containers/web/logs?stdout=true&stderr=true&tail=5",
        "/containers/web/archive?path=/etc",  # a file from the container
        "/containers/web/export",  # its whole file system
        "/containers/web/top",
        "/containers/web/stats",
        "/containers/web/changes",
        "/containers/json",  # running only: all is pinned
        "/containers/json?all=true&filters=x",
        "/containers/json?all=true&size=true",
        "/images/json",
        "/info",
        "/events",
        "/volumes",
        "/secrets",
        "/v1.48/containers/json?all=true",
        "/containers/../info/json",
        "/containers/a%2Fb/json",
    ],
)
def test_any_other_request_is_refused(target: str) -> None:
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(httpx.Request("GET", f"{BASE}{target}"))


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/containers/web/exec"),
        ("POST", "/containers/web/restart"),
        ("POST", "/containers/web/stop"),
        ("POST", "/containers/web/kill"),
        ("POST", "/containers/create"),
        ("DELETE", "/containers/web"),
        ("POST", "/containers/web/attach"),
    ],
)
def test_a_write_is_refused(method: str, path: str) -> None:
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(httpx.Request(method, f"{BASE}{path}"))


def test_the_kind_is_registered_with_no_credential() -> None:
    assert KINDS["docker"] is DOCKER
    assert DOCKER.schema.credential_parts == frozenset()
    assert [t.name for t in DOCKER.tools] == [
        "docker_containers",
        "docker_container",
        "docker_logs",
    ]
    assert {t.name: t.requests for t in DOCKER.tools} == {
        "docker_containers": ("containers",),
        "docker_container": ("inspect",),
        "docker_logs": ("inspect", "logs"),
    }


# --- the probe -----------------------------------------------------------------------------------


async def probe(response: httpx.Response) -> str | None:
    client = ServiceClient(
        "main",
        BASE,
        DOCKER.narrowed(DOCKER.probe_requests),
        transport=httpx.MockTransport(lambda _: response),
    )
    assert DOCKER.probe is not None
    try:
        return (await DOCKER.probe(client)).version
    finally:
        await client.aclose()


async def test_the_probe_reads_the_engine_version() -> None:
    assert await probe(httpx.Response(200, json={"Version": "28.0.0", "ApiVersion": "1.48"})) == (
        "28.0.0"
    )
    assert await probe(httpx.Response(200, json={"Version": "<b>"})) is None


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(403, text="Forbidden"),
        httpx.Response(200, json=[]),
        httpx.Response(200, text="<html>"),
    ],
)
async def test_a_bad_probe_fails(response: httpx.Response) -> None:
    with pytest.raises((ToolError, ServiceError)):
        await probe(response)


# --- docker_containers ---------------------------------------------------------------------------


async def test_containers_are_listed_by_name_without_secrets() -> None:
    output, context = await call(DOCKER, "docker_containers", {LIST: LISTED})
    assert isinstance(output, dk.Containers)
    [sent] = context.sent
    assert (sent.url.path, sent.url.query) == (LIST, b"all=true")
    assert [c.name for c in output.containers] == [
        "<<untrusted:docker.container.name>>cache<</>>",
        "<<untrusted:docker.container.name>>db<</>>",
        "<<untrusted:docker.container.name>>web<</>>",
    ]
    web = output.containers[-1]
    assert web.state == "running"
    assert web.created == "2025-12-16T10:13:20Z"
    assert web.compose_project == "<<untrusted:docker.compose.project>>media<</>>"
    assert [p.model_dump() for p in web.ports] == [
        {"private": 8080, "public": 18080, "protocol": "tcp", "scope": "specific"},
        {"private": 9090, "public": None, "protocol": "udp", "scope": None},
    ]
    assert output.counts == {"running": 2, "exited": 1}
    out = dumped(output) + output.text()
    for secret in SECRETS:
        assert secret not in out


async def test_a_state_filter_and_a_limit() -> None:
    output, _ = await call(DOCKER, "docker_containers", {LIST: LISTED}, {"state": "exited"})
    assert isinstance(output, dk.Containers)
    assert [c.state for c in output.containers] == ["exited"]
    assert output.counts == {"running": 2, "exited": 1}
    output, _ = await call(DOCKER, "docker_containers", {LIST: LISTED}, {"limit": 1})
    assert isinstance(output, dk.Containers)
    assert (output.total, output.returned, output.truncated) == (3, 1, True)
    assert output.text().endswith("(showing 1 of 3)")


async def test_odd_containers_are_kept_with_unknown_fields() -> None:
    odd = [
        {"Names": "web", "State": "zombie", "Created": "yesterday", "Ports": "80", "Labels": []},
        {"Id": "b", "Ports": [{"PrivatePort": 0}, {"PrivatePort": 80, "PublicPort": 70000}, "x"]},
        "not a container",
    ]
    output, _ = await call(DOCKER, "docker_containers", {LIST: odd})
    assert isinstance(output, dk.Containers)
    assert len(output.containers) == 2
    assert output.counts == {"unknown": 2}
    first, second = output.containers
    assert (first.name, first.state, first.created, first.ports) == (None, None, None, [])
    assert [p.model_dump() for p in second.ports] == [
        {"private": 80, "public": None, "protocol": None, "scope": None}
    ]


async def test_a_list_that_is_not_a_list_fails() -> None:
    with pytest.raises(ToolError):
        await call(DOCKER, "docker_containers", {LIST: {"message": "x"}})


# --- docker_container ----------------------------------------------------------------------------


async def test_a_container_in_detail_without_its_environment_command_or_host_paths() -> None:
    output, context = await call(
        DOCKER, "docker_container", {"/containers/web/json": inspection()}, {"container": "web"}
    )
    assert isinstance(output, dk.Detail)
    [sent] = context.sent
    assert sent.url.path == "/containers/web/json"
    assert (output.state, output.health, output.failing_streak) == ("running", "unhealthy", 3)
    assert (output.started, output.finished) == ("2026-12-16T09:00:00.123456Z", None)
    assert (output.restart_count, output.restart_policy, output.error) == (
        2,
        "unless-stopped",
        None,
    )
    assert [c.end for c in output.health_checks] == [
        "2026-12-16T09:52:01Z",
        "2026-12-16T09:53:01Z",
        "2026-12-16T09:54:01Z",
    ]
    assert output.networks == ["<<untrusted:docker.network.name>>media_default<</>>"]
    assert [(m.type, m.read_write) for m in output.mounts] == [("volume", True), ("bind", False)]
    out = dumped(output) + output.text()
    for secret in SECRETS:
        assert secret not in out
    assert "/var/lib/docker" not in out


async def test_a_container_that_failed() -> None:
    failed = inspection(Status="exited", ExitCode=137, OOMKilled=True, Error="OCI runtime error")
    del failed["State"]["Health"]
    output, _ = await call(
        DOCKER, "docker_container", {"/containers/web/json": failed}, {"container": "web"}
    )
    assert isinstance(output, dk.Detail)
    assert (output.state, output.exit_code, output.oom_killed) == ("exited", 137, True)
    assert output.error is not None
    assert "OCI runtime error" in output.error
    assert (output.health, output.health_checks) == (None, [])
    assert "error: " in output.text()


async def test_an_inspection_out_of_shape() -> None:
    odd = {
        "Name": 5,
        "State": {"Health": {"Status": "great", "Log": "x"}},
        "Config": "x",
        "HostConfig": [],
    }
    output, _ = await call(
        DOCKER, "docker_container", {"/containers/web/json": odd}, {"container": "web"}
    )
    assert isinstance(output, dk.Detail)
    assert (output.name, output.health, output.restart_policy, output.networks) == (
        None,
        None,
        None,
        [],
    )
    with pytest.raises(ToolError):
        await call(
            DOCKER,
            "docker_container",
            {"/containers/web/json": {"State": "x"}},
            {"container": "web"},
        )


@pytest.mark.parametrize("name", ["", "-web", "../info", "a/b", "web?x=1", "w" * 129, "web\n"])
async def test_a_container_name_must_be_a_docker_name(name: str) -> None:
    with pytest.raises(ValidationError):
        await call(DOCKER, "docker_container", {}, {"container": name})


# --- docker_logs ---------------------------------------------------------------------------------

ALLOWED = {"log_containers": ["web"]}
LOGS = "/containers/web/logs"


async def test_logs_of_an_allowed_container_are_read_redacted_and_fenced() -> None:
    output, context = await call(
        DOCKER,
        "docker_logs",
        {"/containers/web/json": inspection(), LOGS: MUXED},
        {"container": "web", "lines": 50},
        options=ALLOWED,
    )
    assert isinstance(output, dk.Logs)
    inspect, logs = context.sent
    assert inspect.url.path == "/containers/web/json"
    assert logs.url.path == LOGS
    assert dict(logs.url.params) == {
        "stdout": "true",
        "stderr": "true",
        "timestamps": "true",
        "tail": "50",
    }
    assert [(ln.time, ln.stream) for ln in output.lines] == [
        ("2026-12-16T10:00:00.123456Z", "stdout"),
        ("2026-12-16T10:00:01Z", "stderr"),
        ("2026-12-16T10:00:02Z", "stdout"),
    ]
    assert output.lines[0].text == "<<untrusted:docker.log.line>>started<</>>"
    out = dumped(output) + output.text()
    assert "fake-password-0000" not in out
    assert not output.truncated


async def test_a_tty_container_writes_one_raw_stream() -> None:
    raw = b"2026-12-16T10:00:00Z one\r\n2026-12-16T10:00:01Z two\nno time here\n"
    output, _ = await call(
        DOCKER,
        "docker_logs",
        {"/containers/web/json": inspection(tty=True), LOGS: raw},
        {"container": "web"},
        options=ALLOWED,
    )
    assert isinstance(output, dk.Logs)
    assert [(ln.time, ln.stream) for ln in output.lines] == [
        ("2026-12-16T10:00:00Z", None),
        ("2026-12-16T10:00:01Z", None),
        (None, None),
    ]
    assert output.lines[2].text == "<<untrusted:docker.log.line>>no time here<</>>"


async def test_logs_of_a_container_not_allowed_are_refused_before_any_request() -> None:
    for options in (None, {"log_containers": ["db"]}):
        with pytest.raises(ToolError, match="may not be read"):
            await call(DOCKER, "docker_logs", {}, {"container": "web"}, options=options)


async def test_an_id_or_prefix_that_resolves_to_another_container_is_refused() -> None:
    other = inspection("db")
    with pytest.raises(ToolError, match="no container named it") as raised:
        await call(
            DOCKER,
            "docker_logs",
            {"/containers/web/json": other, LOGS: MUXED},
            {"container": "web"},
            options=ALLOWED,
        )
    assert raised.value is not None


async def test_an_inspection_with_no_tty_setting_is_refused() -> None:
    odd = inspection()
    del odd["Config"]["Tty"]
    with pytest.raises(ToolError, match="no TTY setting"):
        await call(
            DOCKER,
            "docker_logs",
            {"/containers/web/json": odd, LOGS: MUXED},
            {"container": "web"},
            options=ALLOWED,
        )


@pytest.mark.parametrize(
    "body",
    [
        b"\x01\x00\x00",  # a short header
        b"\x01\x00\x00\x00\x00\x00",  # a short header with its zero bytes
        b"\x03\x00\x00\x00\x00\x00\x00\x01x",  # stream 3
        b"\x01\x00\x01\x00\x00\x00\x00\x01x",  # a header byte that is not zero
        frame(1, b"x")[:-1],  # a payload cut short
        b"plain text, not frames",
    ],
)
async def test_a_stream_that_is_not_multiplexed_fails_closed(body: bytes) -> None:
    with pytest.raises(ToolError, match="not a Docker log stream"):
        await call(
            DOCKER,
            "docker_logs",
            {"/containers/web/json": inspection(), LOGS: body},
            {"container": "web"},
            options=ALLOWED,
        )


async def test_only_the_last_lines_asked_for_and_within_the_budget() -> None:
    many = b"".join(
        frame(1, f"2026-12-16T10:00:00Z line {n} {'x' * 1000}\n".encode()) for n in range(500)
    )
    output, _ = await call(
        DOCKER,
        "docker_logs",
        {"/containers/web/json": inspection(), LOGS: many},
        {"container": "web", "lines": 500},
        options=ALLOWED,
    )
    assert isinstance(output, dk.Logs)
    # The tool keeps all 500 lines; the server cuts them once, to what a client takes (#573).
    assert not output.truncated
    assert len(output.lines) == 500
    fitted = fit(output, dk.LogsInput(container="web", lines=500), _answer_size, MAX_RESULT_BYTES)
    assert fitted is not None
    assert 0 < fitted.count < 500
    assert "line 499" in str(fitted.output.lines[-1].text)  # type: ignore[attr-defined]
    assert "(older lines not shown)" in fitted.output.text()
    output, _ = await call(
        DOCKER,
        "docker_logs",
        {"/containers/web/json": inspection(), LOGS: many},
        {"container": "web", "lines": 2},
        options=ALLOWED,
    )
    assert isinstance(output, dk.Logs)
    assert [
        ln.text is not None and f"line {n}" in ln.text
        for ln, n in zip(output.lines, (498, 499), strict=True)
    ] == [True, True]


@pytest.mark.parametrize("lines", [0, 501])
async def test_the_line_count_is_bounded(lines: int) -> None:
    with pytest.raises(ValidationError):
        await call(DOCKER, "docker_logs", {}, {"container": "web", "lines": lines}, options=ALLOWED)


def test_the_allowlist_holds_docker_names_only() -> None:
    assert dk.Options().log_containers == []
    assert dk.Options(log_containers=["web", "db-1"]).log_containers == ["web", "db-1"]
    for bad in (["../x"], ["a b"], [""], ["w"] * 201):
        with pytest.raises(ValidationError):
            dk.Options(log_containers=bad)
    with pytest.raises(ValidationError):
        dk.Options.model_validate({"log_containers": [], "other": 1})


def test_a_created_time_out_of_range_is_unknown() -> None:
    assert dk._created(10**20) is None
    assert dk._created(0) == "1970-01-01T00:00:00Z"


@pytest.mark.parametrize(
    ("payload", "count", "expected"),
    [
        (b"", 3, []),
        (b"\n", 3, [b""]),
        (b"a", 3, [b"a"]),
        (b"a\n", 3, [b"a"]),
        (b"a\nb\nc\n", 1, [b"c"]),
        (b"a\nb\nc\n", 2, [b"b", b"c"]),
        (b"a\nb\nc", 2, [b"b", b"c"]),
        (b"a\nb\nc\n", 5, [b"a", b"b", b"c"]),
        (b"a\r\nb\r\n", 5, [b"a\r", b"b\r"]),
    ],
)
def test_last_lines(payload: bytes, count: int, expected: list[bytes]) -> None:
    assert dk.last_lines(payload, count) == expected


def test_last_lines_splits_only_as_far_as_it_must() -> None:
    """A flood of lines costs a handful of pieces, not one per line."""
    payload = b"ab\n" * 500_000 + b"last\n"
    tracemalloc.start()
    try:
        assert dk.last_lines(payload, 2) == [b"ab", b"last"]
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 5_000_000


async def test_logs_are_parsed_off_the_event_loop(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[int] = []
    real = dk.parse_logs

    def parse(content: bytes, tty: bool, lines: int) -> list[dk.LogLine]:
        seen.append(threading.get_ident())
        return real(content, tty, lines)

    monkeypatch.setattr(dk, "parse_logs", parse)
    output, _ = await call(
        DOCKER,
        "docker_logs",
        {"/containers/web/json": inspection(), LOGS: MUXED},
        {"container": "web", "lines": 50},
        options=ALLOWED,
    )
    assert isinstance(output, dk.Logs)
    assert seen
    assert threading.get_ident() not in seen


def counting(monkeypatch: pytest.MonkeyPatch) -> list[int]:
    built = [0]
    real = dk._line

    def line(stream: Any, raw: bytes, *, first: bool = False) -> dk.LogLine:
        built[0] += 1
        return real(stream, raw, first=first)

    monkeypatch.setattr(dk, "_line", line)
    return built


@pytest.mark.parametrize(
    ("tty", "body"),
    [
        (True, b"x\r" * 1_000_000 + b"\n2026-12-16T10:00:00Z last\n"),  # a progress bar
        (True, b"\n" * 2_000_000 + b"2026-12-16T10:00:00Z last\n"),
        (False, frame(1, b"x\r" * 1_000_000 + b"\n2026-12-16T10:00:00Z last\n")),
        (False, frame(1, b"\n" * 1_000_000) + frame(2, b"2026-12-16T10:00:00Z last\n")),
        (False, frame(1, b"a\n") * 200_000 + frame(1, b"2026-12-16T10:00:00Z last\n")),
        # A line Docker split into many partial frames: joined, and kept only as far as it is read.
        (False, frame(1, b"x") * 200_000 + frame(1, b"\n2026-12-16T10:00:00Z last\n")),
    ],
)
async def test_a_flood_of_lines_builds_only_those_asked_for(
    monkeypatch: pytest.MonkeyPatch, tty: bool, body: bytes
) -> None:
    built = counting(monkeypatch)
    output, _ = await call(
        DOCKER,
        "docker_logs",
        {"/containers/web/json": inspection(tty=tty), LOGS: body},
        {"container": "web", "lines": 3},
        options=ALLOWED,
    )
    assert isinstance(output, dk.Logs)
    # The first answer is read for 3 lines, and a second, at most once, for as many as the blank
    # lines among them say (never more than the bounds of ``_wanted``).
    assert built[0] <= 3 + dk._wanted(3, 0, 3)
    assert len(output.lines) <= 3
    assert output.lines[-1].text == "<<untrusted:docker.log.line>>last<</>>"


async def test_a_huge_line_is_cut_before_it_is_read(monkeypatch: pytest.MonkeyPatch) -> None:
    read: list[int] = []
    real = common.text

    def text(service: str, field: str, value: object, **options: Any) -> str | None:
        read.append(len(str(value)))
        return real(service, field, value, **options)

    monkeypatch.setattr(dk, "text", text)
    body = frame(1, b"2026-12-16T10:00:00Z " + b"y" * 4_000_000 + b"\n")
    output, _ = await call(
        DOCKER,
        "docker_logs",
        {"/containers/web/json": inspection(), LOGS: body},
        {"container": "web"},
        options=ALLOWED,
    )
    assert isinstance(output, dk.Logs)
    [line] = output.lines
    assert line.time == "2026-12-16T10:00:00Z"
    assert 0 < len(str(line.text)) < dk.MAX_LINE_BYTES
    assert read == [dk.MAX_LINE_BYTES - len("2026-12-16T10:00:00Z ")]


async def test_crlf_frames_lose_their_carriage_return() -> None:
    body = frame(1, b"2026-12-16T10:00:00Z one\r\n2026-12-16T10:00:01Z two\r\n")
    output, _ = await call(
        DOCKER,
        "docker_logs",
        {"/containers/web/json": inspection(), LOGS: body},
        {"container": "web"},
        options=ALLOWED,
    )
    assert isinstance(output, dk.Logs)
    assert [ln.text for ln in output.lines] == [
        "<<untrusted:docker.log.line>>one<</>>",
        "<<untrusted:docker.log.line>>two<</>>",
    ]


DIGEST = "sha256:" + "0123456789abcdef" * 4


@pytest.mark.parametrize(
    ("image", "name", "digest"),
    [
        (f"example/app:1.0@{DIGEST}", "example/app:1.0", DIGEST),
        (f"registry.example.org/team/app@{DIGEST}", "registry.example.org/team/app", DIGEST),
        (DIGEST, None, DIGEST),  # an image id: no name to show
        ("example/app:1.0", "example/app:1.0", None),
        # Not a digest in Docker's form: kept in the name, where the redactor still applies.
        (f"example/app@{DIGEST.upper()}", "example/app@SHA256:[REDACTED]", None),
        (f"example/app@{DIGEST}0", "example/app@sha256:[REDACTED]", None),
        (f"example/app@sha512:{'ab' * 32}", "example/app@sha512:[REDACTED]", None),
    ],
)
async def test_an_image_digest_is_returned_whole_beside_the_name(
    image: str, name: str | None, digest: str | None
) -> None:
    listed = [summary("web", "running", Image=image)]
    output, _ = await call(DOCKER, "docker_containers", {LIST: listed})
    assert isinstance(output, dk.Containers)
    [web] = output.containers
    assert web.image == (
        None if name is None else f"<<untrusted:docker.container.image>>{name}<</>>"
    )
    assert web.image_digest == digest


async def test_a_container_in_detail_shows_its_pinned_digest() -> None:
    found = inspection()
    found["Config"]["Image"] = f"example/app:1.0@{DIGEST}"
    output, _ = await call(
        DOCKER, "docker_container", {"/containers/web/json": found}, {"container": "web"}
    )
    assert isinstance(output, dk.Detail)
    assert output.image == "<<untrusted:docker.container.image>>example/app:1.0<</>>"
    assert output.image_digest == DIGEST
    assert f"image {output.image} @{DIGEST}," in output.text()


def test_a_digest_in_free_text_is_still_redacted() -> None:
    # Only the image field takes a digest out: the redactor itself is unchanged.
    assert redact(f"pulled example/app@{DIGEST}") == "pulled example/app@sha256:[REDACTED]"


async def test_the_list_text_shows_the_digest_of_a_container_named_by_image_id() -> None:
    output, _ = await call(
        DOCKER, "docker_containers", {LIST: [summary("web", "running", Image=DIGEST)]}
    )
    assert output.text().endswith(f"Up 3 hours<</>> ({DIGEST})")


# --- GHSA-g586-q6f4-wwfc: a held value across the line cut ----------------------------------------

HELD_PASSWORD = "Zq7-fake-password-0000"
OLDER = b"2026-12-16T09:59:59Z an older line\n"
WIDE_PASSWORD = "Zq7é-fake-密码-0000"  # 2- and 3-byte characters across the byte cut


@pytest.mark.parametrize(
    ("password", "split"),
    [(HELD_PASSWORD, 3), (HELD_PASSWORD, 8), (HELD_PASSWORD, 15), (WIDE_PASSWORD, 5)],
)
async def test_a_held_value_across_the_line_cut_leaves_no_part_of_it(
    password: str, split: int
) -> None:
    # A long hex run before the value shrinks to the marker once redacted, which brings the cut,
    # 8 KiB in, inside what is shown: the first `split` characters of the value are before it.
    stamp, said = b"2026-12-16T10:00:00Z ", b' OPDS Login failed for user "'
    run = b"0123456789abcdef" * dk.MAX_LINE_BYTES
    head = stamp + run[: dk.MAX_LINE_BYTES - len(stamp) - len(said) - split] + said
    # Not the first line of the answer, which has its own edge (see the test after the next).
    body = frame(1, OLDER + head + password.encode() + b'"\n')
    answers = {"/containers/web/json": inspection(), LOGS: body}
    arguments = {"container": "web"}
    unheld, _ = await call(DOCKER, "docker_logs", answers, arguments, options=ALLOWED)
    assert isinstance(unheld, dk.Logs)
    # Without the held value, its first part shows: the cut is where the test means it to be.
    assert password.encode()[:split].decode() in str(unheld.lines[-1].text)
    with holding(HeldSecrets([password])):
        output, _ = await call(DOCKER, "docker_logs", answers, arguments, options=ALLOWED)
    assert isinstance(output, dk.Logs)
    line = output.lines[-1]
    assert str(line.text).endswith("failed for user <</>>")
    assert password[:3] not in str(line.text)
    assert password[:3] not in dumped(output)


@pytest.mark.parametrize("held", [True, False])
async def test_a_first_line_that_is_also_cut_has_two_edges_and_is_not_shown_while_values_are_held(
    held: bool,
) -> None:
    stamp = b"2026-12-16T10:00:00Z "
    said = b' OPDS Login failed for user "'
    run = b"0123456789abcdef" * dk.MAX_LINE_BYTES
    head = stamp + run[: dk.MAX_LINE_BYTES - len(stamp) - len(said) - 8] + said
    body = frame(1, head + HELD_PASSWORD.encode() + b'"\n')
    answers = {"/containers/web/json": inspection(), LOGS: body}
    with holding(HeldSecrets([HELD_PASSWORD] if held else [])):
        output, _ = await call(
            DOCKER, "docker_logs", answers, {"container": "web"}, options=ALLOWED
        )
    assert isinstance(output, dk.Logs)
    [line] = output.lines
    assert line.time == "2026-12-16T10:00:00Z"
    if held:
        assert str(line.text) == f"<<untrusted:docker.log.line>>{REDACTED}<</>>"
    else:
        assert HELD_PASSWORD[:8] in str(line.text)


async def test_a_held_value_inside_the_cut_is_removed_and_the_line_kept() -> None:
    stamp = b"2026-12-16T10:00:00Z "
    line = stamp + b"user " + HELD_PASSWORD.encode() + b" " + b"z" * dk.MAX_LINE_BYTES
    answers = {"/containers/web/json": inspection(), LOGS: frame(1, OLDER + line + b"\n")}
    with holding(HeldSecrets([HELD_PASSWORD])):
        output, _ = await call(
            DOCKER, "docker_logs", answers, {"container": "web"}, options=ALLOWED
        )
    assert isinstance(output, dk.Logs)
    assert str(output.lines[-1].text).startswith(
        f"<<untrusted:docker.log.line>>user {REDACTED} zzz"
    )


@pytest.mark.parametrize("tail", [b"z", "é".encode(), b"\r"])
def test_holding_cuts_a_line_without_a_held_value_where_it_always_did(tail: bytes) -> None:
    raw = b"a" * (dk.MAX_LINE_BYTES - 1) + tail * 8
    unheld = dk._decoded(raw)
    with holding(HeldSecrets([HELD_PASSWORD])):
        assert dk._decoded(raw) in (unheld, unheld.removesuffix("�") + "é")
    assert len(unheld) == dk.MAX_LINE_BYTES - (tail == b"\r")


# --- GHSA-g586-q6f4-wwfc: text Docker cut before MCParr reads it ---------------------------------

STAMP_A, STAMP_B = b"2026-12-16T10:00:00.000000000Z ", b"2026-12-16T10:00:00.000000001Z "


def logs_of(content: bytes, *, tty: bool = False, count: int = 100) -> list[str]:
    with holding(HeldSecrets([HELD_PASSWORD])):
        return [str(line.text) for line in dk.parse_logs(content, tty, count)]


def test_a_value_docker_split_into_two_partial_messages_leaves_no_part() -> None:
    # Docker writes a line longer than 16 KiB as partial messages, each a frame with its own time.
    said = b"login failed for user "
    line = said + b"x" * (16 * 1024 - len(said) - 6) + HELD_PASSWORD.encode() + b" end\n"
    # Not the first line of its stream, which has its own edge.
    content = frame(1, STAMP_A + b"older\n")
    content += frame(1, STAMP_A + line[: 16 * 1024]) + frame(1, STAMP_B + line[16 * 1024 :])
    text = logs_of(content)[-1]
    assert text.startswith("<<untrusted:docker.log.line>>login failed for user xxx")
    for part in (HELD_PASSWORD[:3], HELD_PASSWORD[6:], "end"):
        assert part not in text


def test_partial_frames_are_joined_per_stream_in_the_place_of_their_first_part() -> None:
    content = (
        frame(1, STAMP_A + b"hello ")
        + frame(2, STAMP_A + b"an error\n")
        + frame(1, STAMP_B + b"wor")
        + frame(1, STAMP_B + b"ld\n" + STAMP_B + b"next\n")
        + frame(2, STAMP_B + b"cut off")
    )
    lines = dk.parse_logs(content, False, 100)
    assert [(ln.stream, ln.time, ln.text) for ln in lines] == [
        ("stdout", "2026-12-16T10:00:00Z", "<<untrusted:docker.log.line>>hello world<</>>"),
        ("stderr", "2026-12-16T10:00:00Z", "<<untrusted:docker.log.line>>an error<</>>"),
        ("stdout", "2026-12-16T10:00:00Z", "<<untrusted:docker.log.line>>next<</>>"),
        ("stderr", "2026-12-16T10:00:00Z", "<<untrusted:docker.log.line>>cut off<</>>"),
    ]


@pytest.mark.parametrize("tty", [False, True])
def test_a_first_line_that_starts_with_a_values_end_loses_it(tty: bool) -> None:
    # The first message of an answer may be the rest of a line Docker split before it began.
    rest = STAMP_A + HELD_PASSWORD[5:].encode() + b" end\n"
    assert logs_of(STAMP_A + HELD_PASSWORD[-3:].encode() + b" end\n", tty=True) == [
        f"<<untrusted:docker.log.line>>{REDACTED} end<</>>"  # three characters are enough
    ]
    again = STAMP_B + HELD_PASSWORD[5:].encode() + b" again\n"
    body = rest + again if tty else frame(1, rest) + frame(1, again)
    first, second = logs_of(body, tty=tty)
    assert first == f"<<untrusted:docker.log.line>>{REDACTED} end<</>>"
    # A line after a newline is no continuation: it is shown as written.
    assert second == f"<<untrusted:docker.log.line>>{HELD_PASSWORD[5:]} again<</>>"


@pytest.mark.parametrize(
    ("body", "tty", "count"),
    [
        (STAMP_A + HELD_PASSWORD[-2:].encode() + b" end\n", True, 5),  # under three characters
        (STAMP_A + b"x " + HELD_PASSWORD[5:].encode() + b"\n", True, 5),  # not at the start
        # The first line kept is not the first of the answer: a newline was before it.
        (STAMP_A + b"older\n" + STAMP_B + HELD_PASSWORD[5:].encode() + b"\n", True, 1),
        (frame(1, b"older\n" + STAMP_A + HELD_PASSWORD[5:].encode() + b"\n"), False, 5),
        (frame(1, b"older\n" + STAMP_A + HELD_PASSWORD[5:].encode() + b"\n"), False, 1),
        (
            frame(1, STAMP_A + b"hi ") + frame(1, STAMP_B + b"x\n" + HELD_PASSWORD[5:].encode()),
            False,
            5,
        ),
    ],
)
def test_only_the_very_start_of_an_answer_is_trimmed(body: bytes, tty: bool, count: int) -> None:
    assert REDACTED not in "".join(logs_of(body, tty=tty, count=count))


def check(output: str) -> str | None:
    entry = {"End": "2026-12-16T10:00:00Z", "ExitCode": 1, "Output": output}
    with holding(HeldSecrets([HELD_PASSWORD])):
        _, _, [found] = dk._health({"Status": "unhealthy", "Log": [entry]})
    return found.output


@pytest.mark.parametrize("split", [1, 5, len(HELD_PASSWORD) - 1])
def test_a_health_output_docker_cut_in_a_value_loses_its_first_part(split: int) -> None:
    # Docker keeps 4096 bytes of a check's output and adds "...". A hex run before the value
    # shrinks once redacted, which brings the cut into view.
    run = ("0123456789abcdef" * 300)[: dk.MAX_HEALTH_OUTPUT_BYTES - split - 1]
    output = f"{run} {HELD_PASSWORD[:split]}..."
    assert check(output) == f"<<untrusted:docker.health.output>>{REDACTED} {REDACTED}...<</>>"


def test_a_health_output_cut_at_the_end_of_a_whole_value_loses_all_of_it() -> None:
    value = "Zq7-fake-pass-0000z"  # its last character starts its own upper-case form
    run = ("0123456789abcdef" * 300)[: dk.MAX_HEALTH_OUTPUT_BYTES - len(value) - 1]
    entry = {"End": "2026-12-16T10:00:00Z", "ExitCode": 1, "Output": f"{run} {value}..."}
    with holding(HeldSecrets([value])):
        _, _, [found] = dk._health({"Status": "unhealthy", "Log": [entry]})
    assert found.output == f"<<untrusted:docker.health.output>>{REDACTED} {REDACTED}...<</>>"


def test_a_health_output_docker_did_not_cut_is_left_whole() -> None:
    output = f"login failed for {HELD_PASSWORD[:5]}..."
    assert check(output) == f"<<untrusted:docker.health.output>>{output}<</>>"


# A value with 2-byte characters: a byte cut can fall inside one, leaving U+FFFD at the cut.
NON_ASCII_PASSWORD = "fakeSecrÿtPässwörd0"


def test_a_health_output_docker_cut_inside_a_character_loses_the_values_start() -> None:
    value = NON_ASCII_PASSWORD.encode()
    split = value.index("ÿ".encode()) + 1  # inside ÿ
    run = ("0123456789abcdef" * 300)[: dk.MAX_HEALTH_OUTPUT_BYTES - split - 1]
    output = f"{run} {value[:split].decode('utf-8', 'replace')}..."
    entry = {"End": "2026-12-16T10:00:00Z", "ExitCode": 1, "Output": output}
    with holding(HeldSecrets([NON_ASCII_PASSWORD])):
        _, _, [found] = dk._health({"Status": "unhealthy", "Log": [entry]})
    assert found.output == f"<<untrusted:docker.health.output>>{REDACTED} {REDACTED}...<</>>"


@pytest.mark.parametrize("tty", [False, True])
def test_a_first_line_cut_inside_a_character_loses_the_values_end(tty: bool) -> None:
    value = NON_ASCII_PASSWORD.encode()
    rest = STAMP_A + value[value.index("ÿ".encode()) + 1 :] + b" end\n"
    body = rest if tty else frame(1, rest)
    with holding(HeldSecrets([NON_ASCII_PASSWORD])):
        [line] = dk.parse_logs(body, tty, 10)
    assert line.text == f"<<untrusted:docker.log.line>>{REDACTED} end<</>>"


def test_a_first_line_split_inside_a_password_holding_the_user_name_loses_all_of_it() -> None:
    user, password = "fakeuser", "Qx9-fakeuser-Winter2025-fake"
    body = frame(1, STAMP_A + password[2:].encode() + b" more text\n")
    with holding(HeldSecrets([user, password])):
        [line] = dk.parse_logs(body, False, 10)
    assert line.text == f"<<untrusted:docker.log.line>>{REDACTED} more text<</>>"


def test_a_health_output_cut_inside_a_password_holding_the_user_name_loses_all_of_it() -> None:
    user, password = "admin", "admin.Tr0ub4dor-fake"
    run = ("0123456789abcdef" * 300)[: dk.MAX_HEALTH_OUTPUT_BYTES - 13]
    entry = {"End": "2026-12-16T10:00:00Z", "ExitCode": 1, "Output": f"{run} {password[:12]}..."}
    with holding(HeldSecrets([user, password])):
        _, _, [found] = dk._health({"Status": "unhealthy", "Log": [entry]})
    assert found.output == f"<<untrusted:docker.health.output>>{REDACTED} {REDACTED}...<</>>"


PORTS = [
    {"IP": "203.0.113.9", "PrivatePort": 9090, "PublicPort": 19090, "Type": "udp"},
    {"IP": "::", "PrivatePort": 8080, "PublicPort": 18081, "Type": "tcp"},
    {"PrivatePort": 8080, "Type": "udp"},
    {"IP": "203.0.113.9", "PrivatePort": 8080, "PublicPort": 18080, "Type": "tcp"},
    {"PrivatePort": 80, "Type": "tcp"},
]


async def containers_with(ports: list[Any], **extra: Any) -> dk.Containers:
    listed = [summary("web", "running", Ports=ports, **extra)]
    output, _ = await call(DOCKER, "docker_containers", {LIST: listed})
    assert isinstance(output, dk.Containers)
    return output


async def test_ports_come_by_container_port_protocol_and_published_port() -> None:
    output = await containers_with(PORTS)
    assert [(p.private, p.protocol, p.public) for p in output.containers[0].ports] == [
        (80, "tcp", None),
        (8080, "tcp", 18080),
        (8080, "tcp", 18081),
        (8080, "udp", None),
        (9090, "udp", 19090),
    ]


async def test_the_same_container_in_any_order_gives_the_same_bytes() -> None:
    first = await containers_with(PORTS)
    for shift in range(1, len(PORTS)):
        again = await containers_with(PORTS[shift:] + PORTS[:shift])
        assert dumped(again) == dumped(first)
    assert dumped(await containers_with(PORTS[::-1])) == dumped(first)


async def test_the_same_fifty_ports_are_shown_whatever_the_order() -> None:
    many = [
        {"PrivatePort": port, "PublicPort": port + 1000, "Type": "tcp"} for port in range(1, 121)
    ]
    shown = None
    for ports in (many, many[::-1], many[60:] + many[:60]):
        output = await containers_with(ports)
        got = [p.private for p in output.containers[0].ports]
        assert got == list(range(1, 51))
        shown = shown or dumped(output)
        assert dumped(output) == shown


async def test_a_flood_of_ports_shows_the_same_fifty_whatever_the_order() -> None:
    flood = [{"PrivatePort": 1 + n % 60000, "Type": "tcp"} for n in range(5000)]
    first = await containers_with(flood)
    for ports in (flood[::-1], flood[2500:] + flood[:2500]):
        assert dumped(await containers_with(ports)) == dumped(first)
    assert [p.private for p in first.containers[0].ports] == list(range(1, 51))


async def test_a_container_with_names_from_links_is_named_by_its_own_name() -> None:
    # The link's name sorts before the container's own, so taking the smallest name, or the first,
    # gives the alias.
    for names in (["/aaa/dbalias", "/db"], ["/db", "/aaa/dbalias"]):
        listed = [summary("db", "running", Names=names)]
        output, _ = await call(DOCKER, "docker_containers", {LIST: listed})
        assert isinstance(output, dk.Containers)
        assert output.containers[0].name == "<<untrusted:docker.container.name>>db<</>>"


async def test_containers_come_by_name_and_those_without_one_in_a_fixed_order() -> None:
    nameless = [
        {"Image": "example/b:1", "Created": 2, "State": "running"},
        {"Image": "example/a:1", "Created": 3, "State": "running"},
        {"Image": "example/a:1", "Created": 1, "State": "running"},
    ]
    listed = [summary("web", "running"), summary("db", "running"), *nameless]
    seen = set()
    for shift in range(len(listed)):
        output, _ = await call(DOCKER, "docker_containers", {LIST: listed[shift:] + listed[:shift]})
        assert isinstance(output, dk.Containers)
        seen.add(dumped(output))
        found = output
    assert len(seen) == 1
    assert [c.name for c in found.containers][:3] == [None, None, None]


async def test_sixty_mounts_show_the_same_fifty_whatever_the_order() -> None:
    mounts = [{"Type": "bind", "Destination": f"/m{n:02d}", "RW": True} for n in range(60)]
    seen = set()
    for ordered in (mounts, mounts[::-1], mounts[30:] + mounts[:30]):
        found = inspection() | {"Mounts": ordered}
        output, _ = await call(
            DOCKER, "docker_container", {"/containers/web/json": found}, {"container": "web"}
        )
        assert isinstance(output, dk.Detail)
        seen.add(dumped(output))
        assert len(output.mounts) == 50
        assert output.mounts[-1].destination == "<<untrusted:docker.mount.destination>>/m49<</>>"
    assert len(seen) == 1


async def test_a_mount_with_no_answer_for_writable_has_its_place_before_a_read_only_one() -> None:
    silent = {"Type": "bind", "Destination": "/data"}
    mounts = [{"Type": "bind", "Destination": "/data", "RW": False} for _ in range(50)]
    seen = set()
    for ordered in ([*mounts, silent], [silent, *mounts], [*mounts[:20], silent, *mounts[20:]]):
        found = inspection() | {"Mounts": ordered}
        output, _ = await call(
            DOCKER, "docker_container", {"/containers/web/json": found}, {"container": "web"}
        )
        assert isinstance(output, dk.Detail)
        seen.add(dumped(output))
        assert [m.read_write for m in output.mounts].count(None) == 1
    assert len(seen) == 1


async def test_mounts_come_by_destination_whatever_the_order() -> None:
    mounts = [
        {"Type": "bind", "Destination": "/data", "RW": False},
        {"Type": "volume", "Destination": "/config", "RW": True},
        {"Type": "bind", "Destination": "/data", "RW": True},
        {"Type": "tmpfs", "Destination": "/a", "RW": True},
    ]
    seen = set()
    for shift in range(len(mounts)):
        found = inspection() | {"Mounts": mounts[shift:] + mounts[:shift]}
        output, _ = await call(
            DOCKER, "docker_container", {"/containers/web/json": found}, {"container": "web"}
        )
        assert isinstance(output, dk.Detail)
        seen.add(dumped(output))
        assert [(m.type, m.read_write) for m in output.mounts] == [
            ("tmpfs", True),
            ("volume", True),
            ("bind", False),
            ("bind", True),
        ]
    assert len(seen) == 1
