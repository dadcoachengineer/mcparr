"""The guarded client: R1 at the transport, no redirects, timeouts, and errors without URLs (R4)."""

import json
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest

from mcparr.outbound import client as client_module
from mcparr.outbound.client import (
    GuardedTransport,
    ServiceClient,
    ServiceError,
    make_client,
    origin_of,
)
from mcparr.outbound.rules import RequestList, RequestNotAllowed, RequestRule

BASE = "http://192.0.2.10:8989"
SONARR = RequestList(
    kind="sonarr",
    rules=(
        RequestRule("status", "GET", "/api/v3/system/status"),
        RequestRule("series", "GET", "/api/v3/series/{id}"),
    ),
)

pytestmark = pytest.mark.anyio


class Recorder:
    """A fake network: records every request that reaches it and answers with ``handler``."""

    def __init__(self, handler: httpx.Response | Exception | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self._handler = handler

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        if isinstance(self._handler, Exception):
            raise self._handler
        return self._handler or httpx.Response(200, json={"version": "4.0.0.1"})

    @property
    def transport(self) -> httpx.MockTransport:
        return httpx.MockTransport(self)


async def test_listed_request_reaches_the_network() -> None:
    net = Recorder()
    client = ServiceClient("main", BASE, SONARR, transport=net.transport)
    response = await client.send("status")
    await client.aclose()
    assert response.status == 200
    assert response.content == b'{"version":"4.0.0.1"}'
    assert [str(r.url) for r in net.requests] == [f"{BASE}/api/v3/system/status"]


async def test_unlisted_request_never_reaches_the_network() -> None:
    net = Recorder()
    async with make_client(BASE, SONARR, transport=net.transport) as client:
        for path in ["/api/v3/command", "/api/v3/system/status/extra", "/api/v3/system"]:
            with pytest.raises(RequestNotAllowed):
                await client.get(f"{BASE}{path}")
        with pytest.raises(RequestNotAllowed):
            await client.post(f"{BASE}/api/v3/system/status")
    assert net.requests == []


async def test_request_to_another_origin_is_refused() -> None:
    net = Recorder()
    async with make_client(BASE, SONARR, transport=net.transport) as client:
        for url in [
            "http://198.51.100.7:8989/api/v3/system/status",
            "https://192.0.2.10:8989/api/v3/system/status",
            "http://192.0.2.10:8990/api/v3/system/status",
        ]:
            with pytest.raises(RequestNotAllowed, match="another origin"):
                await client.get(url)
    assert net.requests == []


async def test_request_without_a_timeout_is_refused() -> None:
    net = Recorder()
    guard = GuardedTransport(net.transport, SONARR, httpx.URL(BASE))
    async with httpx.AsyncClient(transport=guard, timeout=None) as client:  # noqa: S113
        with pytest.raises(RequestNotAllowed, match="timeout"):
            await client.get(f"{BASE}/api/v3/system/status")
    async with httpx.AsyncClient(transport=guard, timeout=httpx.Timeout(5.0, read=None)) as client:
        with pytest.raises(RequestNotAllowed, match="timeout"):
            await client.get(f"{BASE}/api/v3/system/status")
    assert net.requests == []


async def test_redirect_is_not_followed() -> None:
    net = Recorder(httpx.Response(302, headers={"location": f"{BASE}/api/v3/series/1"}))
    client = ServiceClient("main", BASE, SONARR, transport=net.transport)
    with pytest.raises(ServiceError) as caught:
        await client.send("status")
    await client.aclose()
    assert caught.value.status == 302
    assert caught.value.reason == "redirect refused"
    assert len(net.requests) == 1


async def test_http_error_carries_service_instance_and_status_but_no_url() -> None:
    net = Recorder(httpx.Response(401, text="bad apikey fake-api-key-0000 for http://192.0.2.10"))
    client = ServiceClient("main", BASE, SONARR, transport=net.transport)
    with pytest.raises(ServiceError) as caught:
        await client.send("series", path={"id": 5})
    await client.aclose()
    message = str(caught.value)
    assert message == "sonarr instance 'main': request failed (HTTP 401)"
    assert (caught.value.kind, caught.value.instance, caught.value.status) == (
        "sonarr",
        "main",
        401,
    )


@pytest.mark.parametrize(
    ("error", "reason"),
    [
        (httpx.ConnectError("connect to http://192.0.2.10:8989 failed"), "unreachable"),
        (httpx.ReadTimeout("read timed out on http://192.0.2.10:8989"), "timed out"),
    ],
)
async def test_network_errors_carry_no_url(error: Exception, reason: str) -> None:
    client = ServiceClient("main", BASE, SONARR, transport=Recorder(error).transport)
    with pytest.raises(ServiceError) as caught:
        await client.send("status")
    await client.aclose()
    assert str(caught.value) == f"sonarr instance 'main': {reason}"
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


async def test_oversized_response_is_refused() -> None:
    net = Recorder(httpx.Response(200, content=b"x" * 2048))
    client = ServiceClient("main", BASE, SONARR, transport=net.transport, max_response_bytes=1024)
    with pytest.raises(ServiceError, match="response too large"):
        await client.send("status")
    await client.aclose()


class Chunks(httpx.AsyncByteStream):
    """A body that arrives in pieces of ``size`` bytes."""

    def __init__(self, body: bytes, size: int) -> None:
        self._body, self._size = body, size

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for at in range(0, len(self._body), self._size):
            yield self._body[at : at + self._size]


LIBRARY = [{"id": n, "title": f"Title {n}", "path": "/data/x"} for n in range(200)]


async def test_a_streamed_array_is_read_element_by_element_past_the_response_limit() -> None:
    body = json.dumps(LIBRARY).encode()
    net = Recorder(httpx.Response(200, stream=Chunks(body, 97)))
    client = ServiceClient("main", BASE, SONARR, transport=net.transport, max_response_bytes=1024)
    seen: list[Any] = []
    await client.send_each("status", seen.append)
    await client.aclose()
    assert len(body) > 1024
    assert seen == LIBRARY
    assert [r.url.path for r in net.requests] == ["/api/v3/system/status"]


async def test_the_array_of_a_member_is_streamed_with_within() -> None:
    body = json.dumps({"version": "1.1", "result": LIBRARY, "after": 1}, indent=1).encode()
    net = Recorder(httpx.Response(200, stream=Chunks(body, 97)))
    client = ServiceClient("main", BASE, SONARR, transport=net.transport, max_response_bytes=1024)
    seen: list[Any] = []
    await client.send_each("status", seen.append, within="result")
    await client.aclose()
    assert len(body) > 1024
    assert seen == LIBRARY


async def test_an_answer_without_that_member_is_a_service_error() -> None:
    net = Recorder(httpx.Response(200, json={"version": "1.1", "error": {"code": 1}}))
    client = ServiceClient("main", BASE, SONARR, transport=net.transport)
    with pytest.raises(ServiceError, match="answer is not a JSON list"):
        await client.send_each("status", lambda _: None, within="result")
    await client.aclose()


async def test_a_streamed_array_over_its_limit_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(client_module, "MAX_STREAMED_BYTES", 1024)
    net = Recorder(httpx.Response(200, stream=Chunks(json.dumps(LIBRARY).encode(), 97)))
    client = ServiceClient("main", BASE, SONARR, transport=net.transport)
    with pytest.raises(ServiceError, match="response too large"):
        await client.send_each("status", lambda _: None)
    await client.aclose()


@pytest.mark.parametrize("body", [b'{"records": []}', b"[1, 2", b"not json", b"[1] [2]"])
async def test_a_streamed_answer_that_is_not_one_array_is_a_service_error(body: bytes) -> None:
    net = Recorder(httpx.Response(200, content=body))
    client = ServiceClient("main", BASE, SONARR, transport=net.transport)
    with pytest.raises(ServiceError) as caught:
        await client.send_each("status", lambda _: None)
    await client.aclose()
    assert str(caught.value) == "sonarr instance 'main': answer is not a JSON list"
    assert caught.value.__cause__ is None
    assert caught.value.__context__ is None


async def test_a_streamed_request_keeps_the_guard_and_the_status_checks() -> None:
    net = Recorder(httpx.Response(404, json=[]))
    client = ServiceClient("main", BASE, SONARR, transport=net.transport)
    with pytest.raises(ServiceError, match="request failed"):
        await client.send_each("status", lambda _: None)
    with pytest.raises(RequestNotAllowed):
        await client.send_each("command", lambda _: None)
    await client.aclose()
    assert len(net.requests) == 1


async def test_interrupted_response_body_is_a_service_error() -> None:
    class BrokenStream(httpx.AsyncByteStream):
        async def __aiter__(self):  # type: ignore[no-untyped-def]
            yield b"partial"
            raise httpx.ReadError("connection reset by 192.0.2.10")

    net = Recorder(httpx.Response(200, stream=BrokenStream()))
    client = ServiceClient("main", BASE, SONARR, transport=net.transport)
    with pytest.raises(ServiceError, match="response interrupted"):
        await client.send("status")
    await client.aclose()


async def test_environment_credentials_are_not_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    netrc = tmp_path / "netrc"
    netrc.write_text("machine 192.0.2.10 login fakeuser password fake-netrc-pw\n", encoding="utf-8")
    monkeypatch.setenv("NETRC", str(netrc))
    net = Recorder()
    client = ServiceClient("main", BASE, SONARR, transport=net.transport)
    await client.send("status")
    await client.aclose()
    assert "authorization" not in net.requests[0].headers


async def test_given_headers_are_sent() -> None:
    net = Recorder()
    client = ServiceClient(
        "main", BASE, SONARR, headers={"X-Api-Key": "fake-key"}, transport=net.transport
    )
    await client.send("status")
    await client.aclose()
    assert net.requests[0].headers["x-api-key"] == "fake-key"


def test_timeout_must_be_positive() -> None:
    with pytest.raises(ValueError, match="timeout"):
        make_client(BASE, SONARR, timeout=0)


@pytest.mark.parametrize(
    ("url", "expected"),
    [
        ("http://192.0.2.10", ("http", "192.0.2.10", 80)),
        ("HTTPS://Sonarr.Example.COM/base", ("https", "sonarr.example.com", 443)),
        ("http://[2001:db8::1]:8989", ("http", "2001:db8::1", 8989)),
    ],
)
def test_origin_of(url: str, expected: tuple[str, str, int]) -> None:
    assert origin_of(httpx.URL(url)) == expected


@pytest.mark.parametrize("url", ["ftp://192.0.2.10/", "file:///etc/passwd", "/relative"])
def test_origin_of_refuses_non_http_urls(url: str) -> None:
    with pytest.raises(ValueError, match="http or https"):
        origin_of(httpx.URL(url))


@pytest.mark.parametrize("url", ["http://user:pw@192.0.2.10/", "http://user@192.0.2.10/"])
def test_origin_of_refuses_user_information(url: str) -> None:
    with pytest.raises(ValueError, match="user information"):
        origin_of(httpx.URL(url))


async def test_request_carrying_user_information_is_refused() -> None:
    net = Recorder()
    async with make_client(BASE, SONARR, transport=net.transport) as client:
        with pytest.raises(RequestNotAllowed):
            await client.get("http://user:fake-pw@192.0.2.10:8989/api/v3/system/status")
    assert net.requests == []


@pytest.mark.parametrize("name", ["Host", "content-length", "Transfer-Encoding", "Connection"])
def test_headers_that_change_where_a_request_goes_are_refused(name: str) -> None:
    with pytest.raises(ValueError, match="cannot be set"):
        ServiceClient("main", BASE, SONARR, headers={name: "x"})


async def test_ssl_environment_is_ignored(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("SSL_CERT_FILE", str(tmp_path / "missing.pem"))
    client = ServiceClient("main", "https://192.0.2.10:9443", SONARR)
    await client.aclose()


@pytest.mark.parametrize("timeout", [0.0, -1.0, float("nan"), float("inf")])
def test_timeout_must_be_finite_and_positive(timeout: float) -> None:
    with pytest.raises(ValueError, match="finite positive"):
        make_client(BASE, SONARR, timeout=timeout)


@pytest.mark.parametrize("url", ["http://[bad/", "http://192.0.2.10:99999/", "http://bad host/"])
def test_invalid_instance_urls_are_refused_at_construction(url: str) -> None:
    with pytest.raises(ValueError, match="URL"):
        make_client(url, SONARR)


@pytest.mark.parametrize(
    ("url", "text"),
    [
        ("http://user:pw@192.0.2.10", "an instance URL must not carry user information"),
        ("http://192.0.2.10:port", "an instance URL is not a valid URL"),
        ("http://xn--a", "an instance URL is not a valid URL"),
    ],
    ids=["userinfo", "port", "punycode"],
)
@pytest.mark.parametrize(
    "build",
    [make_client, lambda url, rules: ServiceClient("main", url, rules)],
    ids=["make_client", "ServiceClient"],
)
def test_the_reading_client_refuses_a_bad_address_in_fixed_words(
    build: Callable[[str, RequestList], object], url: str, text: str
) -> None:
    with pytest.raises(ValueError, match=r"^an instance URL") as caught:
        build(url, SONARR)
    assert type(caught.value) is ValueError
    assert str(caught.value) == text


@pytest.mark.parametrize(
    ("name", "value"),
    [
        ("X-HTTP-Method-Override", "DELETE"),
        ("X-Api-Key", "fake\r\nX-Injected: 1"),
        ("Bad Name", "x"),
    ],
)
def test_method_override_headers_and_invalid_header_text_are_refused(name: str, value: str) -> None:
    with pytest.raises(ValueError, match=r"cannot be set|invalid characters"):
        ServiceClient("main", BASE, SONARR, headers={name: value})


async def test_a_slow_response_is_cut_off_at_the_deadline() -> None:
    async def drip() -> AsyncIterator[bytes]:
        while True:
            yield b"x"
            await anyio.sleep(0.05)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=drip())

    client = ServiceClient(
        "main", BASE, SONARR, timeout=0.1, deadline=0.3, transport=httpx.MockTransport(handler)
    )
    with pytest.raises(ServiceError, match="timed out"):
        await client.send("status")
    await client.aclose()


async def test_a_slow_streamed_array_is_cut_off_at_the_deadline() -> None:
    async def drip() -> AsyncIterator[bytes]:
        yield b"["
        while True:
            yield b"1,"
            await anyio.sleep(0.05)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=drip())

    client = ServiceClient(
        "main", BASE, SONARR, timeout=0.1, deadline=0.3, transport=httpx.MockTransport(handler)
    )
    with pytest.raises(ServiceError, match="timed out"):
        await client.send_each("status", lambda _: None)
    await client.aclose()


def test_deadline_shorter_than_the_timeout_is_refused() -> None:
    with pytest.raises(ValueError, match="deadline"):
        ServiceClient("main", BASE, SONARR, timeout=10, deadline=5)


async def test_a_streaming_request_body_is_refused_by_the_guard() -> None:
    async def body() -> AsyncIterator[bytes]:
        yield b"{}"

    net = Recorder()
    async with make_client(BASE, SONARR, transport=net.transport) as client:
        request = client.build_request("GET", f"{BASE}/api/v3/system/status", content=body())
        with pytest.raises(RequestNotAllowed, match="streaming"):
            await client.send(request)
    assert net.requests == []
