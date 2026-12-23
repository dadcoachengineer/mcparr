"""The realistic corpus for the move of error results, labels and Activity to the shared masker
(#333, step 3, PR 5), against migration bar 1.

Five places of ``mcparr.service`` mask text. Each has a row list here and a function that gives
what the place returns for a row, with nothing held and with :data:`HELD` held (of which
:data:`USER_NAMES` are held only as user names):

- ``error``: ``_error_result``, the text of a tool's failure, as the assistant reads it, line
  breaks kept.
- ``label``: ``_held_label``, a tool name, an instance name, as Activity and an error show them.
- ``client``: ``_client_name``, what a client calls itself.
- ``arguments``: ``_activity_arguments``, a call's arguments as an Activity entry keeps them.
- ``short``: ``_label``, with nothing held, as a validation message uses it.

The rows are what a client can put in an argument that MCParr echoes (an instance name with a URL
or a header in it), what its own errors say (an instance name, a status, a file name), and what an
app's own error looks like (a traceback, a header list, a JSON body). They hold addresses, logins,
header text with and without a space after the colon, paths, and each held value in each form an
app writes it. Every value is fake.

``python tests/service_corpus.py`` prints, as JSON, what this checkout returns for each row;
``--write`` writes the rows and what they return to :data:`SNAPSHOT`: run it on a checkout of
:data:`COMMIT`, under two hash seeds that must agree.
"""

from __future__ import annotations

import base64
import html
import json
import random
import sys
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote

from mcparr import service
from mcparr.safety.redact import HeldSecrets

HERE = Path(__file__).parent
SNAPSHOT = HERE / "safety" / "data" / "service_main_2f77ffa.json"
COMMIT = "2f77ffa"

KEY = "fake-apikey-0000-AbC123"
PASSWORD = "fake-pass-1111"
SYMBOLS = "S3cr3t&P@ss/word+=2024!"
ACCENTED = "na\u00efve-p\u00e4ssword-9"
# Short credentials, and user names held only as such (the owner's rules on #333).
SHORT = ("plex", "movies")
USER_NAMES = ("jsmith", "admin")
HELD = (KEY, PASSWORD, SYMBOLS, ACCENTED, *SHORT, *USER_NAMES)
MODES = ("none", "held")
# Held values for the random texts only (the snapshot of main is of HELD alone): a password with
# every character that a written form changes (``& < > ' " ! %`` and a letter beyond ASCII), and a
# key with an invisible character inside it.
SYMBOL_PASSWORD = "pa&ss<w>rd'\"!%\u00e91xyz"
INVISIBLE_KEY = "fake\u200bkey-2222-XyZ789"
WIDE_HELD = (*HELD, SYMBOL_PASSWORD, INVISIBLE_KEY)


def held_for(mode: str) -> HeldSecrets:
    if mode == "none":
        return HeldSecrets(())
    return HeldSecrets(HELD, watch=USER_NAMES, user_names=USER_NAMES)


def wide_held() -> HeldSecrets:
    """:data:`WIDE_HELD`, with :data:`USER_NAMES` held as user names only."""
    return HeldSecrets(WIDE_HELD, watch=USER_NAMES, user_names=USER_NAMES)


def written(value: str) -> list[str]:
    """``value`` in the forms that follow from writing it again, as :func:`forms` does not: in
    Base64 (standard, URL alphabet, with no padding), glued to an address as ``x@<Base64>`` and
    ``<Base64>@example.com``, as JSON inside JSON (the escapes written again, and a whole
    document escaped as a string), and between tabs, alone."""
    raw = value.encode()
    plain = base64.b64encode(raw).decode()
    url = base64.urlsafe_b64encode(raw).decode()
    once = json.dumps(value)[1:-1]
    twice = json.dumps(once)[1:-1]
    document = json.dumps(json.dumps({"k": value}))[1:-1]
    return [
        plain,
        url,
        plain.rstrip("="),
        f"x@{plain}",
        f"{plain}@example.com",
        f"user={url}",
        once,
        twice,
        document,
        json.dumps({"inner": json.dumps({"k": value})}),
        f"\t{value}\t",
        f"\t{value}",
        f"{value}\t",
        f"x@{value}",
    ]


def forms(value: str) -> list[str]:
    """``value`` as an app writes it back: as held, in each case, percent-encoded, JSON-escaped,
    as HTML references, and split by a zero-width space."""
    escaped = json.dumps(value)[1:-1]
    return [
        value,
        value.upper(),
        value.lower(),
        quote(value, safe=""),
        escaped,
        json.dumps(value, ensure_ascii=False)[1:-1],
        "".join(f"&#{ord(c)};" if not c.isalnum() else c for c in value),
        "".join(f"&#x{ord(c):x};" if not c.isalnum() else c for c in value),
        html.escape(value),
        "\u200b".join(value),
    ]


# What a client may write in the instance argument, and what an app's text holds.
PIECES = (
    "movies",
    "plex-main",
    "Movies (4K)",
    "radarr",
    "nas.example.net",
    "192.0.2.15",
    "192.0.2.15:7878",
    "[2001:db8::15]:7878",
    "2001:db8::15",
    "jane@example.com",
    "jsmith@example.com",
    "admin",
    "Admin",
    "jsmith",
    "https://radarr.example.com/api/v3/queue?apikey=0123456789abcdef0123456789abcdef&page=1",
    "http://192.0.2.15:7878/api/v3/health",
    "https://jsmith:hunter2pass@192.0.2.15/radarr",
    "https://user:pw@[2001:db8::15]/x",
    "Authorization: Bearer abcdef0123456789abcdef0123456789",
    "Authorization: Basic ZmFrZTpmYWtl",
    "X-Plex-Token:abc123def456ghi789",
    "X-Plex-Token: abc123def456ghi789",
    "X-Api-Key:0123456789abcdef0123456789abcdef",
    "Cookie: SID=abc123def456; theme=dark",
    "Cookie:SID=abc123def456",
    "Set-Cookie: qbt_sid_1=abc123def456; HttpOnly",
    "password=hunter2pass&user=jsmith",
    "token=0123456789abcdef0123456789abcdef",
    "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.c2lnbmF0dXJl0123456789",
    "/data/media/Movies/The Lost Harbor (2021)/The.Lost.Harbor.2021.mkv",
    "/config/radarr/logs/radarr.txt",
    "C:\\Users\\jsmith\\AppData\\Local\\Plex Media Server\\Logs",
    "~jsmith/.config/app.yml",
    "Connection refused (192.0.2.15:7878)",
    "Unable to connect to qBittorrent. A task was canceled.",
    "SSL certificate problem for radarr.example.com: certificate has expired",
    "database is locked",
    "Plex Media Server on nas.example.net: X-Plex-Token:abc123",
    "Plexus Rising",
    "Movies for Everyone",
    "Admin of the Dead (2020)",
    "sid_1=abc123",
    "Bearer abcdef123!2001:db8::1",
    "x" * 90,
    "word " * 70,
    "caf\u00e9 \u2013 \u6771\u4eac \U0001f3ac",
    "a\u200bb\u2060c d\u00adE",
    "line one\nline two\r\nline three\ttabbed",
    "trailing space ",
    "",
)
TOOL_NAMES = (
    "radarr_queue",
    "sonarr_history",
    "plex_sessions",
    "no_such_tool",
    "Radarr Queue",
    "radarr-queue 192.0.2.15",
    "tdarr_status\nnext line",
    "t" * 80,
)
CLIENT_NAMES = (
    "claude-code",
    "Claude Desktop",
    "Cursor (0.45)",
    "mcp-inspector",
    "my client on 192.0.2.15",
    "jsmith's laptop",
    "admin-client",
    "client\nwith a break",
    "client\u200bwith\u2060invisible",
    "c" * 100,
    "Unknown MCP Client 1.2.3 (x86_64; Linux; https://example.com/client?token=0123456789abcdef)",
)
TRACEBACK = (
    "Traceback (most recent call last):\n"
    '  File "/app/mcparr/kinds/radarr.py", line 187, in _queue\n'
    "    raise ServiceError('x')\n"
    "mcparr.outbound.client.ServiceError: radarr instance 'movies': unreachable\n"
    "Request to nas.example.net failed at 192.0.2.15\n"
)
HEADERS = (
    "GET /api/v3/queue HTTP/1.1\r\nHost: radarr.example.com\r\n"
    "X-Api-Key:0123456789abcdef0123456789abcdef\r\n"
    "Cookie:SID=abc123def456\r\nAuthorization: Bearer abcdef0123456789abcdef0123456789\r\n"
)
JSON_BODY = (
    '{"error":"Unauthorized","message":"Invalid API key","user":"jsmith","ip":"192.0.2.77",'
    '"path":"/data/media/Movies"}'
)
PAGE = (
    "<html><head><title>502 Bad Gateway</title></head><body><center><h1>502 Bad Gateway</h1>"
    "</center><hr><center>nginx at 203.0.113.9</center></body></html>"
)
BODIES = (TRACEBACK, HEADERS, JSON_BODY, PAGE)

# How a failure is written: the tool's name first, then MCParr's own text about an instance.
SHAPES: tuple[Callable[[str], str], ...] = (
    lambda x: f"no enabled instance named {x!r}",
    lambda x: f"radarr_queue: radarr instance {x!r}: unreachable",
    lambda x: f"radarr_queue: radarr instance {x!r}: request failed (HTTP 502)",
    lambda x: f"radarr_queue: radarr instance {x!r}: login rejected (HTTP 401)",
    lambda x: f"openaudible instance 'books': its log cannot be read ({x})",
    lambda x: f"MCParr's database could not be read: unable to open database file {x}",
    lambda x: f"{x}",
    lambda x: f"plex_sessions: {x} (more text after it)",
    lambda x: f"first line\n{x}\nlast line",
)
# The held values in the same shapes, fewer of them: a value in each form, and a value in context.
ECHOES: tuple[Callable[[str], str], ...] = (
    lambda x: x,
    lambda x: f"no enabled instance named {x!r}",
    lambda x: f"radarr_queue: radarr instance 'movies': HTTP 401 for apikey={x}&page=1",
    lambda x: f"Authorization: Bearer {x}",
    lambda x: f"X-Api-Key:{x}",
    lambda x: f"prefix{x}suffix",
    lambda x: f"first line\nsecond line {x}\nlast line",
    lambda x: '{"error":"Unauthorized","key":"' + x + '"}',
    lambda x: "word " * 90 + x + " tail words after the cut",
)

# Texts a random comparison found where main hid a character that the masker alone showed: main
# removed the held values before it redacted (a shape ended where the marked text ended it, not
# where the original does), and the redactor leaves 8 hex characters after ``@[ipv6]%40``.
FOUND_TEXTS = (
    "20797/GET /api/v3/queue HTTP/1.1\r\nHost: radarr.example.com\r\n"
    "X-Api-Key:0123456789abcdef0123456789abcdef\r\nCookie:SID=abc123def456\r\n"
    "Authorization: Bearer abcdef0123456789abcdef0123456789\r\n%40Movies (4K)\r\n"
    "2001:db8::15%40s3cr3t&p@ss/word+=2024!Admin of the Dead (2020)\\exa\ufe0fmple.com\n"
    "mo\u6771vies%40Plex=",
    "fake&#45;pass&#45;1111:\u200b:admin'f\x00ake-;B\n192.0.2.?47701: "
    "5BFC1af495f9df839138E37aD8009f37<",
    "S3cr3t&P@ss/word+=2024!@2001:db8::15%406deeD56a576B80b51851fB3a495DAAAD0DeDE0 ",
    "https://user:\u6771pw@[2001:db8::15]/x/ plex-main",
)
FOUND_ARGUMENTS: tuple[dict[str, Any], ...] = (
    {
        "title": "90676?MOVIES/",
        "instance": [
            "S3cr3t&#x26;P&#x40;ss&#x2f;word&#x2b;&#x3d;2024&#x21;\n"
            "na\xefve&#x2d;p\xe4ssword&#x2d;9"
            '"plex-mainhttps://user:\u6771pw@[2001:db8::15]/x/\xad|jsmith?FAKE-PASS-1111(',
            None,
            True,
        ],
    },
    {
        "limit": {
            "n": "S3cr3t&P@ss/word+=2024!@2001:db8::15%406deeD56a576B80b51851fB3a495DAAAD0DeDE0 "
        }
    },
)


# Texts a random comparison with the wide held values found, where an answer showed what main's
# hid: a value in Base64 with a character inside it that a fence keeps (U+FE0F) or that JSON
# writes as an escape, in a place where the held-value search of the redactor finds nothing; and
# the texts of the review of this move (a password as JSON writes it beside its Base64 and an
# address, a key with a zero-width character in JSON inside JSON, a user name in Base64 after
# ``x@`` and alone between tabs).
_B64_USER = base64.b64encode(b"jsmith").decode()
_B64_PASSWORD = base64.b64encode(SYMBOL_PASSWORD.encode()).decode()
WIDE_FOUND = (
    "user=cGEmc3M\ufe0f8dz5yZCciISXDqTF4eXo=<pa\x7f&<",
    "anNtaXRo'x@cGEmc\x7f3M8dz5yZCciISXDqTF4eXo=&",
    "plex\t ZmFrZS1wYXNzLTExMTE=/\u200b\\na\u00efve-p\u00e4ssword-9;ZmFrZS1wYXN 3649 jsmith: ",
    "52884/user=ZmFrZS1hcGlrZXktMDAwMC1BYkMxMjM=&\u00e9>pa&ss<w>rd'\\\"!%\\u00e91xyz@x@"
    "ZmFrZeKAi2tleS0yMjIyLVh5Wjc4OQ==\n",
    json.dumps(SYMBOL_PASSWORD)[1:-1] + f" {_B64_PASSWORD}@example.com",
    json.dumps(json.dumps(INVISIBLE_KEY)[1:-1])[1:-1] + " and " + json.dumps(INVISIBLE_KEY),
    f"x@{_B64_USER}",
    f"\t{USER_NAMES[0]}\t",
    f"it said\t{USER_NAMES[1]}\tonly",
)


def errors() -> list[str]:
    rows = [shape(piece) for shape in SHAPES for piece in PIECES]
    rows += [body for body in BODIES]
    rows += [f"radarr_queue: radarr instance 'movies': {body}" for body in BODIES]
    rows += [
        "radarr_queue: internal error; see MCParr's log",
        "radarr_queue: timed out",
        "radarr_queue: the result could not be returned",
        "radarr_queue: the result is too large",
        "radarr_queue: a request was refused by MCParr's request list",
        "radarr_queue: invalid arguments: limit: Input should be less than or equal to 500; "
        "instance: Input should be a valid string",
        "title: give at least one letter, digit or other mark that is not a space",
    ]
    rows += [echo(form) for value in HELD for form in forms(value) for echo in ECHOES]
    rows += FOUND_TEXTS
    return rows


def labels() -> list[str]:
    rows = [*TOOL_NAMES, *PIECES, *CLIENT_NAMES]
    rows += [form for value in HELD for form in forms(value)]
    rows += [f"{value} and more" for value in HELD]
    rows += [f"x{value}y" for value in HELD]
    rows += ["w" * 50 + value + "tail" for value in HELD]
    rows += ["w" * 60 + form for form in forms(KEY)]
    rows += ["w" * 250 + form for form in forms(KEY)]
    rows += FOUND_TEXTS
    return rows


def client_names() -> list[str]:
    return [
        *CLIENT_NAMES,
        *PIECES[:20],
        *forms(KEY),
        *forms(PASSWORD),
        *forms("plex"),
        *FOUND_TEXTS,
        "",
    ]


def arguments() -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = [
        {},
        {"instance": "movies", "limit": 50},
        {"instance": "movies", "limit": 5, "page": 2, "include_all": True, "since": None},
        {"filter": {"user": "jsmith", "tags": ["a", "b"], "nested": [{"k": 1.5}]}},
    ]
    rows += [{"instance": "movies", "query": piece} for piece in PIECES]
    rows += [{"title": piece, "limit": 10} for piece in PIECES[:30]]
    rows += [{"a": piece, "b": piece} for piece in PIECES[14:30]]
    rows += [{piece: 1} for piece in PIECES[:20]]
    rows += [{"query": form} for value in HELD for form in forms(value)]
    rows += [{"instance": "movies", "title": f"{value} and {value}"} for value in HELD]
    rows += [{"q": "w" * 1990 + form} for form in forms(KEY)]
    rows += [{"q": "w" * 1900 + f"{form} then more text after the cut " * 3} for form in forms(KEY)]
    rows += [{"q": f"x Bearer abcdef123!2001:db8::1 y {value}"} for value in HELD]
    rows += [*FOUND_ARGUMENTS, *({"q": text} for text in FOUND_TEXTS)]
    return rows


def short_labels() -> list[str]:
    return [*TOOL_NAMES, *PIECES]


def client_context(name: str) -> Any:
    info = SimpleNamespace(name=name)
    return SimpleNamespace(session=SimpleNamespace(client_params=SimpleNamespace(client_info=info)))


def _error_text(held: HeldSecrets, message: str) -> str:
    content = service._error_result(message, held).content[0]
    return str(getattr(content, "text", ""))


def returned(mode: str) -> dict[str, list[str]]:
    """What each place returns for its rows, with ``mode`` held."""
    held = held_for(mode)
    out: dict[str, list[str]] = {
        "error": [_error_text(held, row) for row in errors()],
        "label": [service._held_label(held, row) for row in labels()],
        "client": [service._client_name(client_context(row), held) for row in client_names()],
        "arguments": [service._activity_arguments(held, row) for row in arguments()],
    }
    if mode == "none":
        out["short"] = [service._label(row) for row in short_labels()]
    return out


def rows() -> dict[str, list[Any]]:
    return {
        "error": errors(),
        "label": labels(),
        "client": client_names(),
        "arguments": arguments(),
        "short": short_labels(),
    }


def snapshot() -> dict[str, Any]:
    return {
        "commit": COMMIT,
        "held": list(HELD),
        "user_names": list(USER_NAMES),
        "rows": rows(),
        "returned": {mode: returned(mode) for mode in MODES},
    }


def main(arguments: list[str]) -> None:
    if arguments == ["--write"]:
        SNAPSHOT.write_text(json.dumps(snapshot(), ensure_ascii=False) + "\n", encoding="utf-8")
        return
    sys.stdout.write(json.dumps({mode: returned(mode) for mode in MODES}, ensure_ascii=False))


if __name__ == "__main__":
    main(sys.argv[1:])


# --- random texts, for the tests that compare the new code with main on texts nobody chose ---

_SEPARATORS = (
    " ",
    " ",
    " ",
    "\n",
    "\r\n",
    "\t",
    ": ",
    ":",
    "=",
    "&",
    "?",
    "/",
    "'",
    '"',
    "(",
    ")",
    "[",
    "]",
    "@",
    "%40",
    "!",
    ",",
    ";",
    "|",
    "<",
    ">",
    "\\",
    "",
)
_NOISE = (
    "\u200b",
    "\u00ad",
    "\u2060",
    "\ufe0f",
    "\u00e9",
    "\u6771",
    "\U0001f3ac",
    "\x00",
    "\x7f",
    "\u202e",
    "\u3000",
)
_WORDS = (
    "token",
    "password",
    "apikey",
    "Bearer",
    "Cookie",
    "Authorization",
    "user",
    "host",
    "HTTP",
    "error",
    "failed",
    "refused",
    "radarr",
    "Plex",
    "movies",
    "PLEX",
    "Admin",
    "http://",
    "https://",
    "192.0.2.",
    "203.0.113.",
    "2001:db8::",
    "example.com",
    "x264",
    "1080p",
)


def random_texts(seed: int, count: int) -> list[str]:
    """``count`` texts that follow from ``seed`` alone: pieces of the corpus, each held value in
    each form, words that open a secret's shape, numbers and noise, joined by separators that
    shapes read."""
    chooser = random.Random(seed)  # noqa: S311 - a repeatable corpus, not a secret
    held = [form for value in WIDE_HELD for form in [*forms(value), *written(value)]]
    pieces = [*PIECES, *held, *_WORDS, *BODIES]
    texts: list[str] = []
    for _ in range(count):
        parts: list[str] = []
        for _ in range(chooser.randint(1, 9)):
            roll = chooser.random()
            if roll < 0.55:
                part = chooser.choice(pieces)
            elif roll < 0.7:
                part = str(chooser.randint(0, 99999))
            elif roll < 0.8:
                part = "".join(
                    chooser.choice("0123456789abcdefABCDEF") for _ in range(chooser.randint(4, 40))
                )
            elif roll < 0.9:
                part = chooser.choice(_NOISE)
            else:
                part = chooser.choice(pieces)[: chooser.randint(0, 12)]
            if chooser.random() < 0.15 and len(part) > 2:
                cut = chooser.randint(1, len(part) - 1)
                part = part[:cut] + chooser.choice(_NOISE) + part[cut:]
            parts.append(part)
            parts.append(chooser.choice(_SEPARATORS))
        texts.append("".join(parts))
    return texts


def random_arguments(seed: int, count: int) -> list[dict[str, Any]]:
    """``count`` argument mappings from ``seed``: strings from :func:`random_texts`, and the
    other kinds of value JSON holds."""
    chooser = random.Random(seed)  # noqa: S311 - a repeatable corpus, not a secret
    texts = random_texts(seed + 1, count * 3)
    rows: list[dict[str, Any]] = []
    for index in range(count):
        row: dict[str, Any] = {}
        for _ in range(chooser.randint(1, 4)):
            roll = chooser.random()
            key = (
                texts[chooser.randrange(len(texts))]
                if roll < 0.15
                else chooser.choice(("instance", "q", "title", "limit", "filter"))
            )
            value: Any
            if roll < 0.6:
                value = texts[chooser.randrange(len(texts))]
            elif roll < 0.7:
                value = chooser.randint(0, 500)
            elif roll < 0.8:
                value = [texts[chooser.randrange(len(texts))], None, True]
            else:
                value = {"n": texts[index * 3 % len(texts)]}
            row[key] = value
        rows.append(row)
    return rows
