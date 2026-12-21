"""The client behind a request on MCParr's port, after ``server.trusted_proxies`` (#324).

One resolver serves every use: the web interface's login throttling and Test reservation count by
it, and Activity records it for each MCP call over HTTP. ``X-Forwarded-For`` is read only when the
direct peer is a trusted proxy, so a client cannot forge it. The result decides no access.
"""

from __future__ import annotations

import ipaddress
from typing import Final

from starlette.requests import HTTPConnection

type Network = ipaddress.IPv4Network | ipaddress.IPv6Network
type Address = ipaddress.IPv4Address | ipaddress.IPv6Address

# How many X-Forwarded-For entries, from the nearest, are read at most.
MAX_FORWARDED_HOPS: Final = 32


def parse_address(text: str) -> Address | None:
    try:
        return ipaddress.ip_address(text.strip().removeprefix("[").removesuffix("]"))
    except ValueError:
        return None


def client_address(connection: HTTPConnection, trusted: tuple[Network, ...]) -> Address | None:
    """The client's address, or None when the peer has none (a Unix socket, say).

    Behind a trusted proxy, the client is the nearest ``X-Forwarded-For`` hop that is not itself
    a trusted proxy. Without trusted proxies the header is ignored, so it cannot be forged.
    """
    peer = parse_address(connection.client.host) if connection.client is not None else None
    if peer is None:
        return None

    def is_trusted(address: Address) -> bool:
        # An IPv4-mapped address (a dual-stack socket's ::ffff:192.0.2.9) is matched in both forms,
        # against IPv4 networks and against IPv6 ones written to hold it (#15).
        forms: list[Address] = [address]
        if isinstance(address, ipaddress.IPv6Address) and address.ipv4_mapped is not None:
            forms.append(address.ipv4_mapped)
        return any(form in network for form in forms for network in trusted)

    client = peer
    if is_trusted(peer):
        hops = [h for v in connection.headers.getlist("x-forwarded-for") for h in v.split(",")]
        for hop in reversed(hops[-MAX_FORWARDED_HOPS:]):
            address = parse_address(hop)
            if address is None:
                break
            client = address
            if not is_trusted(address):
                break
    return client


def address_text(address: Address) -> str:
    """``address`` as Activity shows it: an IPv4-mapped address as its IPv4 form, and an IPv6
    address without its zone, which is free text a forwarded hop could carry."""
    if isinstance(address, ipaddress.IPv6Address):
        if address.ipv4_mapped is not None:
            return str(address.ipv4_mapped)
        return str(ipaddress.IPv6Address(address.packed))
    return str(address)
