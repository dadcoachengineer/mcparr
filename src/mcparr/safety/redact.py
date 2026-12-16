"""Value-shape redaction of free text (PRD rule R4).

Structured results are projected by allowlist; this redactor is the backstop for free text (log
lines, error bodies). It replaces, in this order:

1. credential-bearing headers (``Authorization``, ``Cookie``, ``X-Api-Key``, ``X-Plex-Token`` and
   similar), in ``Name: value`` and ``"Name": "value"`` forms;
2. user information in a URL (``scheme://user:password@``);
3. whole tracker URLs: any URL whose text holds ``announce`` or ``scrape``;
4. secret parameters (``apikey``, ``token``, ``passkey``, ``password`` and similar) in query
   strings, ``name=value`` and ``name: value`` text, and JSON ``"name": "value"`` pairs;
5. email addresses;
6. IPv6 and IPv4 addresses (an IPv4 address is four whole numbers from 0 to 255 with no further
   ``.digit`` part on either side, so a version such as ``4.0.20.3014`` is left intact);
7. long hexadecimal runs (32 or more) and long token-like runs (20 or more characters mixing upper
   case, lower case and digits).

It over-redacts rather than under-redacts: it is a backstop, not a parser.
"""

from __future__ import annotations

import ipaddress
import re

REDACTED = "[REDACTED]"
REDACTED_URL = "[REDACTED-URL]"
REDACTED_EMAIL = "[REDACTED-EMAIL]"
REDACTED_IP = "[REDACTED-IP]"

_HEADER_NAMES = (
    r"authorization|proxy-authorization|cookie|set-cookie|x-api-key|x-plex-token|x-auth-token"
)
_CREDENTIAL_PARAMS = (
    r"api[_-]?key|apitoken|api[_-]?token|access[_-]?token|refresh[_-]?token|auth[_-]?token|token|"
    r"passkey|pass[_-]?key|authkey|auth[_-]?key|torrent[_-]?pass|password|passwd|pwd|secret|"
    r"client[_-]?secret|session[_-]?id|sessionid|sid|cookie|key|x-plex-token|activation[_-]?bytes"
)

_HEADER_QUOTED = re.compile(rf'(?i)("(?:{_HEADER_NAMES})"\s*:\s*")(?:[^"\\]|\\.)*(")')
_HEADER_PLAIN = re.compile(rf"(?i)\b((?:{_HEADER_NAMES})\s*:\s*)[^\r\n]+")
_URL_USERINFO = re.compile(r"(?i)\b([a-z][a-z0-9+.-]*://)[^/\s@]+@")
_TRACKER_URL = re.compile(r"(?i)\b(?:https?|udp|wss?)://[^\s\"'<>]*(?:announce|scrape)[^\s\"'<>]*")
_SECRET_JSON = re.compile(rf'(?i)("(?:{_CREDENTIAL_PARAMS})"\s*:\s*")(?:[^"\\]|\\.)*(")')
_SECRET_PARAM = re.compile(
    rf"(?i)(?<![A-Za-z0-9_-])((?:{_CREDENTIAL_PARAMS})[\"']?\s*[=:]\s*[\"']?)[^\s&;,\"'#]+"
)
_EMAIL = re.compile(r"[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(?:\.[A-Za-z0-9-]+)+")
_IPV6 = re.compile(
    r"(?<![0-9A-Za-z:.])((?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4})(?:%[0-9A-Za-z]+)?(?![0-9A-Za-z:])"
)
_IPV4 = re.compile(r"(?<!\d)(?<!\d\.)(\d{1,3}(?:\.\d{1,3}){3})(?!\.?\d)")
_LONG_HEX = re.compile(r"(?<![0-9A-Za-z])[0-9A-Fa-f]{32,}(?![0-9A-Za-z])")
_TOKEN_LIKE = re.compile(r"(?<![0-9A-Za-z_-])[0-9A-Za-z_-]{20,}(?![0-9A-Za-z_-])")


def _ipv6(match: re.Match[str]) -> str:
    candidate = match.group(1)
    if candidate.strip(":") == "":
        return match.group(0)
    try:
        ipaddress.IPv6Address(candidate)
    except ValueError:
        return match.group(0)
    return REDACTED_IP


def _ipv4(match: re.Match[str]) -> str:
    if all(int(part) <= 255 for part in match.group(1).split(".")):
        return REDACTED_IP
    return match.group(0)


def _token_like(match: re.Match[str]) -> str:
    run = match.group(0)
    if (
        any(c.isupper() for c in run)
        and any(c.islower() for c in run)
        and any(c.isdigit() for c in run)
    ):
        return REDACTED
    return run


def redact(text: str) -> str:
    """Return ``text`` with every secret-shaped value replaced by a marker."""
    text = _HEADER_QUOTED.sub(rf"\1{REDACTED}\2", text)
    text = _HEADER_PLAIN.sub(rf"\1{REDACTED}", text)
    text = _URL_USERINFO.sub(rf"\1{REDACTED}@", text)
    text = _TRACKER_URL.sub(REDACTED_URL, text)
    text = _SECRET_JSON.sub(rf"\1{REDACTED}\2", text)
    text = _SECRET_PARAM.sub(rf"\1{REDACTED}", text)
    text = _EMAIL.sub(REDACTED_EMAIL, text)
    text = _IPV6.sub(_ipv6, text)
    text = _IPV4.sub(_ipv4, text)
    text = _LONG_HEX.sub(REDACTED, text)
    return _TOKEN_LIKE.sub(_token_like, text)
