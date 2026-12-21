"""The client address after ``server.trusted_proxies``, shared by the web interface and Activity
(#324). The trust rule itself is proven through both: test_web_api.py and test_http.py."""

from __future__ import annotations

import ipaddress
from types import SimpleNamespace
from typing import Any

import pytest
from starlette.requests import HTTPConnection, Request

from mcparr.forwarded import Network, address_text, client_address
from mcparr.service import _transport

PROXIES: tuple[Network, ...] = (ipaddress.ip_network("192.0.2.0/28"),)


def request(client: tuple[str, int] | None, **headers: str) -> Request:
    scope: dict[str, Any] = {
        "type": "http",
        "method": "POST",
        "path": "/mcp",
        "headers": [(k.encode(), v.encode()) for k, v in headers.items()],
        "client": client,
    }
    return Request(scope)


@pytest.mark.parametrize("client", [None, ("unix-socket", 0)])
def test_a_peer_without_an_ip_address_has_none(client: tuple[str, int] | None) -> None:
    # A Unix socket, say: the forwarded header is not read without a peer to trust.
    connection: HTTPConnection = request(client, **{"x-forwarded-for": "203.0.113.5"})
    assert client_address(connection, PROXIES) is None


def test_an_http_call_without_a_peer_address_records_none() -> None:
    runtime: Any = SimpleNamespace(
        config=SimpleNamespace(server=SimpleNamespace(trusted_proxies=()))
    )
    http: Any = SimpleNamespace(request=request(None))
    stdio: Any = SimpleNamespace(request=None)
    assert _transport(http, runtime) == ("http", None)
    assert _transport(stdio, runtime) == ("stdio", None)


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("192.0.2.5", "192.0.2.5"),
        ("::ffff:192.0.2.5", "192.0.2.5"),
        ("2001:db8::1", "2001:db8::1"),
        ("2001:db8::1%eth0", "2001:db8::1"),
    ],
)
def test_an_address_is_shown_without_its_zone_and_mapped_as_ipv4(text: str, shown: str) -> None:
    assert address_text(ipaddress.ip_address(text)) == shown
