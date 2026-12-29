"""Strategies for credentials that MCParr does not hold (#367, rule D).

A held value is found by the value itself. The rules that read a text without knowing the secret
are the key names (``password=``, ``"api_key": "..."``, a header, a cookie, a query, YAML, an
environment variable, the user part of a URL, ``Bearer``) and the shapes (a long run of hex, a
long run of letters and digits that changes class often, a JSON Web Token, a key in a download
link). Each case here is a text and the one secret in it, which nothing holds, so these rules are
the only thing that can hide it.

What ``safety/redact.py`` says it does not read is not made: a number as a JSON value without
quotes, a credential in an argv element of its own, a name it does not know (``pass``), a value
with a space, ``&``, ``;``, ``,`` or ``#`` that has no quotes, an unkeyed ``Bearer`` value of
under 24 letters with no digit, symbol or padding, double-encoded URLs and short base64.
"""

from __future__ import annotations

import base64
import itertools
import json
import string
from collections.abc import Callable
from urllib.parse import quote

from hypothesis import strategies as st

from safety.hyp_gen import add_vocabulary

# Each ending that ``_CREDENTIAL_SUFFIXES`` lists, written one way each, so that dropping any of
# them leaves a name that nothing else hides.
SUFFIXES = (
    "apikey",
    "api_key",
    "api-key",
    "api_token",
    "access_token",
    "refresh-token",
    "auth_token",
    "token",
    "passkey",
    "pass_key",
    "auth_key",
    "torrent_pass",
    "password",
    "passwd",
    "pwd",
    "secret",
    "session_id",
    "sessionid",
    "sess_id",
    "sid",
    "cookie",
    "key",
    "auth",
    "authorization",
    "activation_bytes",
)
PREFIXES = ("", "", "", "my_", "SONARR__AUTH__", "x-", "app.", "db_")
HEADERS = (
    "Authorization",
    "Proxy-Authorization",
    "X-Api-Key",
    "X-Plex-Token",
    "X-Auth-Token",
    "X-Emby-Token",
    "X-MediaBrowser-Token",
)
ADDRESSES_OF_USERINFO = ("192.0.2.1", "irc.example.net", "[2001:db8::1]", "2001:db8::1")

add_vocabulary(
    *SUFFIXES,
    *PREFIXES,
    *HEADERS,
    "mcp",
    "default",
    "export",
    "set-cookie",
    "cookie",
    "basic",
    "bearer",
    "httponly",
    "user",
    "dial",
    "remote",
    "path",
    "other",
    "https://user:",
    "get",
    "server",
    "200",
    "v1",
    "id",
    "request",
    "status",
    "error",
    "detail",
    "message",
    "code",
    "tv.example.net",
    "host.example",
    "api",
    "12",
    "1",
    "2",
    "irc.example.net",
    "6697",
    "download",
    "rss",
    "torrent",
    "eyJ",
)

_LETTERS = string.ascii_letters + string.digits
# What an unquoted value is made of: no space and none of ``& ; , # " '``, nothing the redactor
# says it leaves.
_PLAIN = _LETTERS + "-_.~!$*^+/"
# What a quoted value (or one in JSON) may hold: spaces and the characters a plain one may not.
_RICH = string.ascii_letters + string.digits + " -_.~!$*^+/&;,#<>@:?=()[]{}|"


@st.composite
def names(draw: st.DrawFn, suffix: str | None = None) -> str:
    """A credential name: an ending from :data:`SUFFIXES` (``suffix``, if given), with a prefix or
    none, in lower, upper or title case. Makes no name that the redactor does not know
    (``pass``)."""
    name = draw(st.sampled_from(PREFIXES)) + (suffix or draw(st.sampled_from(SUFFIXES)))
    return draw(st.sampled_from([name, name, name.upper(), name.title()]))


def _value(alphabet: str, least: int = 4, most: int = 19) -> st.SearchStrategy[str]:
    """A value of ``least`` to ``most`` characters; under 20, so that no shape pass hides it, and
    one that starts and ends with a letter or digit, so that nothing joins it to what is around."""
    edge = st.text(_LETTERS, min_size=1, max_size=1)
    return st.builds(
        lambda first, middle, last: first + middle + last,
        edge,
        st.text(alphabet, min_size=least - 2, max_size=most - 2),
        edge,
    )


def plain_values() -> st.SearchStrategy[str]:
    return _value(_PLAIN)


def rich_values() -> st.SearchStrategy[str]:
    return _value(_RICH)


def passwords() -> st.SearchStrategy[str]:
    """The password of a URL's user part: letters and digits, as the issues behind the rule write
    them (``hunter2x``)."""
    return st.text(_LETTERS, min_size=4, max_size=16)


def strong_passwords() -> st.SearchStrategy[str]:
    """A password the rule for a host of one word reads (#562): 8 to 16 letters and digits with at
    least one of each. A shorter one, or one of letters alone, is left shown there on purpose."""
    return st.text(_LETTERS, min_size=8, max_size=16).filter(
        lambda v: any(c.isdigit() for c in v) and any(c.isalpha() for c in v)
    )


def bearer_values() -> st.SearchStrategy[str]:
    """What ``Bearer`` takes whole: 8 characters or more with a digit in them. Makes no value of
    letters alone under 24, which the redactor says it leaves."""
    return st.text(_LETTERS + "._~+/-", min_size=8, max_size=19).filter(
        lambda v: any(c.isdigit() for c in v) and v[0] not in "=-"
    )


Case = tuple[str, str]  # the text and the one secret in it
KeyedCase = tuple[str, str, str]  # and where a text may be cut: see :func:`keyed`

# How a secret is written before a plain place takes it.
_ENCODE: dict[str, Callable[[str], str]] = {
    "as it is": lambda s: s,
    "as it is, again": lambda s: s,
    "percent": lambda s: quote(s, safe=""),
}


def _plain_case(draw: st.DrawFn, suffix: str | None) -> Case:
    secret = draw(plain_values())
    written = _ENCODE[draw(st.sampled_from(sorted(_ENCODE)))](secret)
    name, header = draw(names(suffix)), draw(st.sampled_from(HEADERS))
    word = draw(st.sampled_from(("login", "failed", "retry", "lorem")))
    places = {
        "assigned": f"{name}={written}",
        "spaced": f"{name} = {written}",
        "colon": f"{name}: {written}",
        "colon, tight": f"{name}:{written}",
        "environment": f"export {name.upper()}={written}",
        "query": f"https://tv.example.net/api?a=1&{name}={written}&b=2",
        "query, first": f"https://tv.example.net/api?{name}={written}&x=1",
        "percent separator": f"{name}%3D{written}",
        "yaml": f"  {name}: {written}\n  other: 1",
        "header": f"{header}: {written}",
        "cookie": f"Cookie: a=1; {name}={written}; path=/",
        "set-cookie": f"Set-Cookie: {name}={written}; HttpOnly",
    }
    return f"{word} {places[draw(st.sampled_from(sorted(places)))]} {word}", secret


def _rich_case(draw: st.DrawFn, suffix: str | None) -> Case:
    secret = draw(rich_values())
    name = draw(names(suffix))
    word = draw(st.sampled_from(("login", "failed", "retry", "lorem")))
    places = {
        "json": json.dumps({"error": word, "detail": {name: secret}}),
        "json, ascii": json.dumps({name: secret}, ensure_ascii=True),
        "json, spaced": json.dumps({name: secret}, indent=2),
        "json in json": json.dumps({"message": json.dumps({name: secret, "code": 1})}),
        "quoted": f'{name}="{secret.replace(chr(34), "")}"',
        "single quoted": f"{name}='{secret.replace(chr(39), '')}'",
        "colon, quoted": f'{name}: "{secret}"',
    }
    place = draw(st.sampled_from(sorted(places)))
    if place in ("quoted", "single quoted"):
        secret = secret.replace('"', "").replace("'", "")
    return f"{word} {places[place]} {word}", secret


def _bearer_case(draw: st.DrawFn, suffix: str | None) -> Case:
    secret = draw(bearer_values())
    word = draw(st.sampled_from(("login", "failed", "retry", "lorem")))
    name = draw(names(suffix))
    places = {
        "authorization": f"Authorization: Bearer {secret}",
        "bare": f"{word} Bearer {secret} {word}",
        "scheme word": f"{name}=Bearer {secret}",
        "json": json.dumps({"Authorization": f"Bearer {secret}"}),
    }
    return places[draw(st.sampled_from(sorted(places)))], secret


def _userinfo_case(draw: st.DrawFn, suffix: str | None) -> Case:
    secret = draw(passwords())
    where = draw(st.sampled_from(ADDRESSES_OF_USERINFO))
    at = draw(st.sampled_from(("@", "@", "%40")))
    port = draw(st.sampled_from(("", ":6697")))
    if where == "2001:db8::1":
        port = ""
    start = draw(st.sampled_from(("", "https://", "remote=", "dial ", "server=")))
    after = draw(st.sampled_from(("", "/", " refused", ".")))
    return f"{start}user:{secret}{at}{where}{port}{after}", secret


BARE_HOSTS = ("nas", "intranet", "192", "irc", "db1", "my-host_2")


def _bare_case(draw: st.DrawFn, suffix: str | None) -> Case:
    """A login whose host is one word with no port, which a cut may end anywhere."""
    secret = draw(strong_passwords())
    host = draw(st.sampled_from(BARE_HOSTS))
    at = draw(st.sampled_from(("@", "@", "%40")))
    start = draw(st.sampled_from(("", "remote=", "dial ", "server=", "proxy=")))
    after = draw(st.sampled_from(("", "/", " refused", ".", ":6697")))
    return f"{start}user:{secret}{at}{host}{after}", secret


@st.composite
def keyed(draw: st.DrawFn, suffix: str | None = None) -> KeyedCase:
    """A secret of 4 to 19 characters after a key's name, written as a log, a query, a header, a
    cookie, YAML, an environment variable, JSON, a URL's user part or ``Bearer`` writes it, once
    as it is and once percent-encoded where a plain place takes that. The last item says where a
    text may be cut: ``anywhere``, ``whole`` (not inside the secret), ``open quote`` (not inside
    it or right after it), ``all or none`` (before the secret, or not at all) or ``from the at``
    (before the secret, or once its ``@`` is whole)."""
    kinds = (
        ("plain", "plain", "rich")
        if suffix
        else ("plain", "plain", "rich", "bearer", "userinfo", "bare")
    )
    kind = draw(st.sampled_from(kinds))
    value, secret = {
        "plain": _plain_case,
        "rich": _rich_case,
        "bearer": _bearer_case,
        "userinfo": _userinfo_case,
        "bare": _bare_case,
    }[kind](draw, suffix)
    # A name tells a value whatever its length. A ``Bearer`` value needs its 8 characters and a
    # digit, and a user part its ``@`` and a host, so a text cut inside a ``Bearer`` value, or
    # anywhere inside a URL's user part and host, is not one the redactor reads. A login with no
    # scheme and a host of one word is read from the end of its ``@`` (#562).
    where = {"bearer": "whole", "userinfo": "all or none", "bare": "from the at"}.get(
        kind, "anywhere"
    )
    if f"'{secret}" in value:
        # An apostrophe before small letters is read as one in a word (``'tis``), not as a quote
        # (``quoted_values``), so a single-quoted value that a cut leaves open is not read, and
        # that includes a cut right after the value (``'a 00``).
        where = "open quote"
    return value, secret, where


def _looks_random(run: str) -> bool:
    """Upper case, lower case and digits, changing class on a third of the characters or more: the
    shape that ``redact.py`` says it hides (a run that changes less is a word or a number)."""
    kinds = [("U" if c.isupper() else "l" if c.islower() else "d") for c in run]
    changes = sum(a != b for a, b in itertools.pairwise(kinds))
    return len(set(kinds)) == 3 and changes * 3 >= len(run)


def _b64url(raw: bytes) -> str:
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _has_capital_or_dash(raw: bytes) -> bool:
    return any(c == "-" or c.isupper() for c in _b64url(raw))


@st.composite
def shaped(draw: st.DrawFn) -> Case:
    """A secret that only its shape gives away, with no key's name before it: 32 or more hex
    digits, 20 or more letters and digits in three kinds of character that change often, or a JSON
    Web Token, or the random part of one of MCParr's own tokens. The lengths that sit on the
    limits (20, 32) are drawn often."""
    kind = draw(st.sampled_from(("hex", "hex", "token", "token", "jwt", "mcp")))
    head = ""
    if kind == "hex":
        size = draw(st.sampled_from((32, 32, 33, 40, 64)))
        secret = draw(st.text("0123456789abcdef", min_size=size, max_size=size))
        secret = draw(st.sampled_from((secret, secret.upper())))
    elif kind == "token":
        size = draw(st.sampled_from((20, 20, 21, 24, 32, 40)))
        secret = draw(st.text(_LETTERS, min_size=size, max_size=size).filter(_looks_random))
    elif kind == "mcp":
        # One of MCParr's own tokens: the random part is the secret, which its prefix gives away.
        head = draw(st.sampled_from(("mcp_default_", "mcp_k3m9q2xa_")))
        secret = _b64url(draw(st.binary(min_size=32, max_size=32).filter(_has_capital_or_dash)))
    else:
        parts = [
            "eyJ" + _b64url(draw(st.binary(min_size=6, max_size=24))),
            _b64url(draw(st.binary(min_size=8, max_size=30))),
            _b64url(draw(st.binary(min_size=0, max_size=30))),
        ]
        secret = ".".join(parts)
    word = draw(st.sampled_from(("login", "failed", "retry", "lorem")))
    secret_as_written = head + secret
    places = {
        "bare": f"{word} {secret_as_written} {word}",
        "id": f"id={secret_as_written}",
        "colon": f"request: {secret_as_written}",
        "json": json.dumps({"id": secret_as_written, "error": word}),
        "path": f"GET /v1/{secret_as_written}/status",
        "brackets": f"({secret_as_written}) [{secret_as_written}]",
        "twice": f"{secret_as_written} {secret_as_written}",
    }
    return places[draw(st.sampled_from(sorted(places)))], secret


@st.composite
def digit_keys(draw: st.DrawFn) -> Case:
    """A key of 16 or more characters in a download link that is mostly digits with a letter or
    two that read as a word (``tea``): no word reads in it, only a long number does. Makes no key
    under 16 characters, no key of digits alone (a number, which the redactor leaves) and no link
    without a word of a download in its path."""
    digits = draw(st.text(string.digits, min_size=9, max_size=16))
    front = draw(st.sampled_from(("a", "tea", "Ivan", "ab")))
    back = draw(st.sampled_from(("", "e", "ate", "oa")))
    key = front + digits + back
    if len(key) < 16:
        key += "0" * (16 - len(key))
    link = draw(
        st.sampled_from(
            (
                f"https://host.example/download/1/{key}",
                f"https://host.example/rss/{key}/12.torrent",
                f"GET /torrent/12/{key} 200",
            )
        )
    )
    return link, key


def places_outside(value: str, piece: str, *, through_end: bool = False) -> list[int]:
    """The places a text can be cut at (1 up to 8 past its end) that split no occurrence of
    ``piece``. With ``through_end`` the place right after each occurrence is left out too."""
    spans = []
    at = value.find(piece)
    while at != -1:
        spans.append((at, at + len(piece)))
        at = value.find(piece, at + 1)
    extra = 1 if through_end else 0
    return [n for n in range(1, len(value) + 9) if not any(a < n < b + extra for a, b in spans)]
