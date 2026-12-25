"""Hypothesis settings, strategies and the leak test for the masking tests (#367).

The strategies build text from parts, as a log, a JSON body, a header or a link is written, and
plant fake secrets in it. Every value is fake: documentation addresses, ``example`` domains, and
secrets made up from letters and digits.

What the oracle calls a leak: a piece of 2 or more characters of a planted secret, in any form
the redactor claims to read (as written, upper case, lower case, percent-encoded, JSON-escaped,
HTML-escaped), that stands in an answer and that the text the strategies write around the secret
cannot explain. The text around is a fixed vocabulary (:data:`BENIGN`), so a piece that is part of
a word of that vocabulary is not counted (``an`` is in ``failed``), and every other piece is. A
secret made from :data:`RARE` characters, which no word of the vocabulary holds, is judged at
every piece; a secret of any letters is judged where its pieces are not in the vocabulary.

The settings: the examples are fixed, ``derandomize`` makes every run the same, and there is no
deadline, since a deadline judges the speed of the machine. ``MCPARR_HYPOTHESIS_EXAMPLES=100000``
runs each test that long, by hand.
"""

from __future__ import annotations

import functools
import html
import json
import os
import re
import string
from collections.abc import Callable
from urllib.parse import quote, quote_plus

from hypothesis import HealthCheck, settings
from hypothesis import strategies as st

from mcparr.safety.fence import strip_invisible
from mcparr.safety.redact import HELD_MARK, TRUNCATED, _prepared

# --- settings ------------------------------------------------------------------------------------


def tuned(examples: int, *, most: int | None = None) -> settings:
    """The settings of one test: ``examples`` in CI, or what ``MCPARR_HYPOTHESIS_EXAMPLES`` says
    (at most ``most``, for a test that is run many times over). ``MCPARR_HYPOTHESIS_RANDOM=1``
    turns ``derandomize`` off, so that each run draws other texts (for a long run)."""
    given = os.environ.get("MCPARR_HYPOTHESIS_EXAMPLES")
    return settings(
        max_examples=min(int(given), most or int(given)) if given else examples,
        derandomize=os.environ.get("MCPARR_HYPOTHESIS_RANDOM") != "1",
        deadline=None,
        database=None,
        print_blob=True,
        # Only the speed check is off (a machine under load). The others stay on, so that a
        # strategy which throws most examples away, or draws too much, is noticed.
        suppress_health_check=[HealthCheck.too_slow],
    )


# --- the vocabulary around a secret --------------------------------------------------------------

WORDS = [
    "lorem",
    "login",
    "failed",
    "for",
    "at",
    "connect",
    "refused",
    "error",
    "retry",
    "ok",
    "from",
    "to",
    "user",
    "host",
    "the",
    "was",
    "with",
    "in",
    "on",
    "status",
    "code",
    "request",
    "response",
    "upstream",
    "timeout",
    "reading",
    "closed",
    "after",
    "attempt",
    "service",
    "example",
    "net",
    "org",
    "com",
    "download",
    "torrent",
    "rss",
    "dl",
    "live",
    "movie",
    "series",
    "timeshift",
    "api",
]
KEY_NAMES = ("password", "token", "apikey", "api_key", "secret", "key", "passwd", "pwd")
ADDRESSES = ("192.0.2.1", "192.0.2.19", "198.51.100.9", "203.0.113.12", "2001:db8::1")
HOSTS = ("host.example", "tv.example.net", "svc.example.org", "a.b.example.com")
MARKERS = ("[REDACTED]", "[REDACTED-IP]", "[REDACTED-EMAIL]", "[REDACTED-HOST]", "[REDACTED-URL]")
STAMPS = ("2021-01-02T10:11:12Z", "2021-01-02 10:11:12,120", "Jan  2 10:11:12")
# What a fence and a cut write around a text.
WRAP = ("<<untrusted:svc.f>>", "<</>>", "…[truncated]", "…[truncated before redaction]")

_BASE = " ".join(
    (
        *WORDS,
        *KEY_NAMES,
        *ADDRESSES,
        *HOSTS,
        *MARKERS,
        *STAMPS,
        *WRAP,
        "Bearer",
        "Authorization",
        "Content-Type",
        "application/json",
        "https",
        "http",
        "X-Api-Key",
        "Cookie",
        "session",
        "username",
        "get.php",
        "player_api.php",
        "u002F",
        "u0026",
        "amp",
        "quot",
        "lt",
        "gt",
        "REDACTED",
        "svc",
        "x27",
        "x2F",
        "3A",
        "2F",
        "40",
        "3D",
        "26",
        "20",
        "21",
        "22",
        "25",
        "2B",
    )
).casefold()

_LETTERS = string.ascii_letters + string.digits
BENIGN = _BASE
# The 12 letters and digits that the vocabulary uses least, in either case: a secret made of them
# has few pieces that the vocabulary can explain, so each of its pieces is judged.
_RAREST = sorted(string.ascii_lowercase + string.digits, key=lambda c: (BENIGN.count(c), c))[:12]
RARE = "".join(sorted(_RAREST)) + "".join(sorted(_RAREST)).upper()


# --- secrets -------------------------------------------------------------------------------------

_SPECIAL = "!$*^~"


def _secret_of(alphabet: str, least: int, most: int) -> st.SearchStrategy[str]:
    return st.text(alphabet=alphabet, min_size=least, max_size=most)


@st.composite
def _with_invisible(draw: st.DrawFn) -> str:
    base = draw(_secret_of(_LETTERS, 8, 24))
    at = draw(st.integers(1, len(base) - 1))
    return base[:at] + draw(st.sampled_from(["\u200b", "\u00ad", "\u2060"])) + base[at:]


def long_secrets() -> st.SearchStrategy[str]:
    """A secret of 8 to 36 characters, which the redactor finds anywhere in a text: lower-case
    hex, letters and digits, letters and digits with a few of ``!$*^~``, only RARE characters,
    letters and digits with an invisible character inside, lower-case letters alone (no shape
    pass hides those), or 2 or 3 such words with spaces (8 characters or more in all, since the
    redactor reads a value of 7 or fewer as a whole word only).
    Makes no secret under 8 characters, no non-ASCII one and none that is a word or an address."""
    return st.one_of(
        _secret_of("0123456789abcdef", 8, 36),
        _secret_of(_LETTERS, 8, 36),
        _secret_of(_LETTERS + _SPECIAL, 8, 24),
        _secret_of(RARE, 8, 24),
        _with_invisible(),
        # What no shape pass hides, so that only the value does: lower-case letters (and a few
        # digits), and words with spaces between them.
        _secret_of(string.ascii_lowercase, 8, 16),
        _secret_of(string.ascii_lowercase + "0123456789", 8, 12),
        st.lists(_secret_of(string.ascii_lowercase, 3, 7), min_size=2, max_size=3)
        .map(" ".join)
        .filter(lambda value: len(value) >= 8),
        # A value with characters that an encoder writes another way.
        _secret_of(string.ascii_lowercase + string.digits + "<>&\"'/+%@:#?=!$*^~ \\", 8, 16),
        _secret_of(string.ascii_lowercase + string.digits + "<>&\"'/+%@:#?=!$*^~ \\", 8, 16),
    )


def short_secrets() -> st.SearchStrategy[str]:
    """A secret of 4 to 7 characters, which the redactor finds only as a whole word."""
    return st.one_of(_secret_of(_LETTERS, 4, 7), _secret_of(RARE, 4, 7))


def forms_of(secret: str) -> set[str]:
    """The written forms the oracle looks for: as it is, in either case, percent-encoded,
    JSON-escaped and HTML-escaped."""
    plain = {
        secret,
        quote(secret, safe=""),
        quote(secret),
        quote_plus(secret),
        quote(quote(secret, safe=""), safe=""),
        strip_invisible(secret),
        json.dumps(secret)[1:-1],
        json.dumps(secret, ensure_ascii=False)[1:-1],
        html.escape(secret),
    }
    return {f for form in plain for f in (form, form.upper(), form.lower())}


@functools.cache
def _vocabulary() -> tuple[re.Pattern[str], re.Pattern[str], tuple[str, ...]]:
    """What the text around a secret is made of: its escapes (``%2F``, ``&amp;``, ``\\u0026``), and
    each word of the strategies' fixed vocabulary, found only as a whole word."""
    words = tuple(sorted(set(re.findall(r"[a-z0-9]+", BENIGN)), key=len, reverse=True))
    escapes = re.compile(
        r"%(?:25)*(?:3a|2f|5b|5d|3f|3d|3b|5c|26|40|20|2b)|&(?:amp|lt|gt|quot|#x27|#39);"
        r"|(?:\\+|%(?:25)*5c)+u00[0-9a-f]{2}"
    )
    names = re.compile(r"(?<![a-z0-9])(?:" + "|".join(map(re.escape, words)) + r")(?![a-z0-9])")
    return escapes, names, words


# How far before its limit a text may be cut: the fence's wrapper and a mark kept whole take room.
_SLACK = 64


def words_at_cut(value: str, limit: int) -> tuple[str, ...]:
    """The words that a cut of ``value`` to about ``limit`` characters may have ended in, each
    whole (the end of the cut text and what follows it in ``value``). A way that fences its answer
    cuts a little before ``limit``, so the places up to :data:`_SLACK` characters before are
    tried. Call it where :func:`answers` does, with the held values
    in place."""
    full = _prepared(value, len(value) + len(TRUNCATED))
    found: list[str] = []
    for end in range(max(1, limit - _SLACK), min(limit + _SLACK, len(full) - 1) + 1):
        head = re.search(r"[A-Za-z0-9]+\Z", full[:end])
        goes_on = re.match(r"[A-Za-z0-9]*", full[end:])
        if head and goes_on:
            # A held value's mark is no part of a word: the parts around it are the words.
            found.extend(w for w in (head.group(0) + goes_on.group(0)).split(HELD_MARK) if w)
    return tuple(dict.fromkeys(found))


def explained(answer: str, words_cut: tuple[str, ...] = ()) -> str:
    """``answer`` in lower case with what the text around a secret explains taken out (each
    escape, each whole word of the vocabulary and, when the text was cut, the start of a word that
    the cut may have ended in, which ``words_cut`` gives whole: see :func:`words_at_cut`) and a
    ``\\x00`` in its place, so that two pieces never join into a new one. Nothing else is
    excused: not the start of a word that the text does not hold there."""
    escapes, names, words = _vocabulary()
    low = answer.casefold()
    # An escape that the cut split (``%255`` of ``%255B``, ``&am``, ``\\u00``): its start only.
    low = re.sub(
        r"(?:%(?:25)*[2-5]?|&(?:a(?:mp?)?|lt?|gt?|q(?:u(?:ot?)?)?|#(?:x(?:2)?|3)?)?"
        r"|\\+u(?:0(?:0[0-9a-f]?)?)?)(?=…\[truncated|<</>>|\Z)",
        "\x00",
        low,
    )
    tail = re.search(r"([a-z0-9]+)(?=…\[truncated|<</>>|\Z)", low)
    if tail:
        run = tail.group(1)
        # The word may start after an escape (``%252Ftorrent``: ``torrent``).
        for whole in (w.casefold() for w in words_cut):
            if not whole.startswith(run):
                continue
            for k in range(len(run)):
                before = low[: tail.start(1) + k]
                if whole[k:] in words and (k == 0 or re.search(escapes.pattern + r"\Z", before)):
                    return names.sub(
                        "\x00",
                        escapes.sub("\x00", low[: tail.start(1) + k] + "\x00" + low[tail.end(1) :]),
                    )
    return names.sub("\x00", escapes.sub("\x00", low))


def leaked(
    secrets: list[str], answer: str, *, least: int = 2, words_cut: tuple[str, ...] = ()
) -> str | None:
    """A piece of ``least`` or more characters (one of them a letter or a digit: a piece of signs
    alone, such as ``__`` or ``//``, is in the text around a secret by chance, which gave false
    alarms at 20,000 examples) of one of ``secrets``, in a form that
    :func:`forms_of` writes, that ``answer`` holds once :func:`explained` has taken out what the
    text around the secret explains; None if there is none. The piece may be any part of the
    secret. ``words_cut`` are the words a cut may have ended in, if the text was cut."""
    seen = explained(answer, words_cut)
    for secret in secrets:
        for form in forms_of(secret):
            low = form.casefold()
            for start in range(len(low) - least + 1):
                for end in range(start + least, min(len(low), start + 14) + 1):
                    piece = low[start:end]
                    if piece in seen and any(c.isalnum() for c in piece):
                        return piece
            if len(low) > 14 and low in seen:
                return low
    return None


# --- places for a secret in a text ---------------------------------------------------------------

Placer = Callable[[str, str, str], str]


def _json_body(key: str, secret: str, word: str) -> str:
    return json.dumps({"error": word, "detail": {key: secret}})


def _json_in_json(key: str, secret: str, word: str) -> str:
    return json.dumps({"message": json.dumps({key: secret, "code": 1}), "word": word})


# How a secret is written before it is placed: as it is, or as an encoder or a person writes it.
ENCODINGS: dict[str, Callable[[str], str]] = {
    "as it is": lambda s: s,
    "as it is, again": lambda s: s,
    "percent": lambda s: quote(s, safe=""),
    "percent, plus": quote_plus,
    "percent twice": lambda s: quote(quote(s, safe=""), safe=""),
    "html": html.escape,
    "upper": str.upper,
    "lower": str.lower,
    "invisible dropped": strip_invisible,
}

PLACERS: dict[str, Placer] = {
    "bare": lambda key, s, w: f"{w} {s} {w}",
    "assigned": lambda key, s, w: f"{key}={s}",
    "colon": lambda key, s, w: f"{key}: {s}",
    "quoted": lambda key, s, w: f'{key}="{s}"',
    "single quoted": lambda key, s, w: f"{key}='{s}'",
    "bearer": lambda key, s, w: f"Authorization: Bearer {s}",
    "header": lambda key, s, w: f"X-Api-Key: {s}",
    "cookie": lambda key, s, w: f"Cookie: session={s}; path=/",
    "userinfo": lambda key, s, w: f"https://user:{s}@{w}.example/x",
    "userinfo, address": lambda key, s, w: f"http://user:{s}@192.0.2.19:9091/x",
    "query": lambda key, s, w: f"https://tv.example.net/api?{key}={s}&x=1",
    "query, first": lambda key, s, w: f"https://tv.example.net/api?x=1&{key}={s}",
    "json": lambda key, s, w: _json_body(key, s, w),
    "json, ascii": lambda key, s, w: json.dumps({key: s}, ensure_ascii=True),
    "json in json": lambda key, s, w: _json_in_json(key, s, w),
    "glued before": lambda key, s, w: f"{w}{s}",
    "glued after": lambda key, s, w: f"{s}{w}",
    "glued both": lambda key, s, w: f"{w}-{s}_{w}",
    "twice": lambda key, s, w: f"{s} {s}",
    "invisible": lambda key, s, w: f"{key}={s[: len(s) // 2]}\u200b{s[len(s) // 2 :]}",
    "soft hyphen": lambda key, s, w: f"{key}={s[:3]}\u00ad{s[3:]}",
    "in brackets": lambda key, s, w: f"({s}) [{s}] <{s}>",
}
# What a short secret (under 8 characters) may stand in: only where it is a word of its own.
WHOLE_WORD = frozenset(PLACERS) - {"glued before", "glued after", "glued both"}


# What the places write around a secret (a port, a path, a name of a parameter) is vocabulary too.
BENIGN = (
    BENIGN
    + " "
    + " ".join(
        place(name, "", word).casefold()
        for place in PLACERS.values()
        for name in KEY_NAMES[:2]
        for word in ("login",)
    )
    + " lorem"
)
RELEASES = (
    "Some.Show.S01E02.1080p.WEB-DL.x264-GRP",
    "Matrix.1999.1080p.BluRay.x264-GRP",
    "Some.Movie.2023.1080p.mkv",
    "The.General.1926.2160p.AMZN.WEB-DL.DDP2.0.H.265-TESTGRP",
)
BENIGN += " " + " ".join(RELEASES).casefold() + " https://r.example/go?u="
# The escapes of ``quote`` for the characters of a link, once and twice.
BENIGN += " " + " ".join(
    quote(quote(c, safe=""), safe="").casefold() + " " + quote(c, safe="").casefold()
    for c in ":/[]?=&@ ;"
)
# The fence writes ``&``, ``<`` and ``>`` as HTML.
BENIGN += " " + html.escape(BENIGN)


def add_vocabulary(*phrases: str) -> None:
    """Add the words of ``phrases`` to what the oracle explains (a module that writes more names
    around its secrets than this one does)."""
    global BENIGN
    BENIGN += " " + " ".join(phrases).casefold()
    _vocabulary.cache_clear()


@st.composite
def log_words(draw: st.DrawFn) -> str:
    """A few words of a log line, with a stamp, an address or a host name now and then."""
    parts = draw(
        st.lists(
            st.one_of(
                st.sampled_from(WORDS),
                st.sampled_from(WORDS),
                st.sampled_from(ADDRESSES),
                st.sampled_from(HOSTS),
                st.sampled_from(STAMPS),
            ),
            max_size=6,
        )
    )
    return " ".join(parts)


@st.composite
def texts_with(
    draw: st.DrawFn,
    secrets: list[str],
    *,
    whole_word_only: bool = False,
    longest: int = 0,
) -> str:
    """A text that holds each of ``secrets`` once to three times, each in a place from
    :data:`PLACERS`, among log words, with a separator of a space, a comma, a semicolon, a line
    break or a tab. With ``longest``, repeated filler is added in front, so that a limit of 500
    falls in the text.
    Makes no text that is a table, XML, a stack trace or has a character outside the printable
    ASCII range."""
    names = sorted(WHOLE_WORD) if whole_word_only else sorted(PLACERS)
    parts: list[str] = [draw(log_words())]
    for secret in secrets:
        for _ in range(draw(st.integers(1, 3))):
            place = PLACERS[draw(st.sampled_from(names))]
            written = ENCODINGS[draw(st.sampled_from(sorted(ENCODINGS)))](secret)
            key, word = draw(st.sampled_from(KEY_NAMES)), draw(st.sampled_from(WORDS))
            parts.append(place(key, written, word))
            parts.append(draw(log_words()))
    glue = draw(st.sampled_from([" ", " ", ", ", "; ", "\n", "\t", " | "]))
    body = glue.join(p for p in parts if p)
    if longest:
        body = "lorem " * draw(st.integers(0, longest // 6)) + body
    return body


# --- text for the masker against the redactor ----------------------------------------------------

MIXED_HELD = ("hunter2x", "Tok3nValue9", "jsmith", "192.0.2.77", "nas.example.com")
_V6 = (
    "2001:db8::1",
    "[2001:db8::1]",
    "2001:db8:1::a",
    "[2001:db8:1::a%br-lan]",
    "::ffff:192.0.2.1",
)
_NOT_ADDRESSES = (
    "12:30:45",
    "aa:bb:cc:dd:ee:ff",
    "1:2:3:4:5:6:7:8",
    "std::vector",
    "16:9",
    "1.2.3",
)
_LOGINS = ("user", "jsmith", "john.smith@example.com", "ab", "x" * 70, "Release.Name.2160p")
_SECRETS = ("hunter2x", "Tok3nValue9", "p%21ss", "a" * 40, "Zq7xW9pLmN2vB4", "q900000")
_KEYS = ("password=", "token=", "apikey: ", "Bearer ", "remote=", "server=", "key=", "sid_1=")
_ENDINGS = ("", "", "", ":6697", "/", "/path", ".", ":", ": refused", ",", ")", "]")
_GLUE = ("", " ", " ", ":", "@", "%40", "/", "=", ".", "-", "&", ",", "]", "[", "_", "\n")
_ADDRESS_POOL = (*ADDRESSES, *_V6, *_NOT_ADDRESSES, "300.1.1.1", "nas", "irc.example.net")


@st.composite
def _piece(draw: st.DrawFn) -> str:
    pick = draw(st.integers(0, 10))
    address = draw(st.sampled_from(_ADDRESS_POOL))
    if pick == 0:
        return address
    if pick == 1:
        return draw(
            st.sampled_from(["john.smith@example.com", "x%40example.org", "ops@host.example"])
        )
    if pick in (2, 3):
        scheme = draw(st.sampled_from(["", "", "https://", "http://", "ssh://"]))
        key = draw(st.sampled_from(("", "", *_KEYS)))
        login, secret = draw(st.sampled_from(_LOGINS)), draw(st.sampled_from(_SECRETS))
        at = draw(st.sampled_from(["@", "%40", "@", "@"]))
        return f"{key}{scheme}{login}:{secret}{at}{address}{draw(st.sampled_from(_ENDINGS))}"
    if pick == 4:
        return draw(st.sampled_from(_LOGINS)) + "@" + address + draw(st.sampled_from(_ENDINGS))
    if pick == 5:
        return draw(st.sampled_from(_KEYS)) + draw(st.sampled_from((*_SECRETS, *MIXED_HELD)))
    if pick == 6:
        return draw(st.sampled_from(MIXED_HELD)) * draw(st.sampled_from([1, 1, 2]))
    if pick == 7:
        return draw(st.text("0123456789abcdef", min_size=8, max_size=40))
    if pick == 8:
        return draw(st.sampled_from(MARKERS))
    if pick == 9:
        return draw(st.sampled_from(WORDS))
    return draw(st.text(".:@/-%[]=&_", min_size=1, max_size=4))


@st.composite
def mixed_texts(draw: st.DrawFn) -> tuple[str, list[str]]:
    """A text of 1 to 5 pieces (an address, an email, a login before an address, a key or a token
    after its name, a held value, a marker, a word, or a few punctuation marks) with a glue or
    none between them, and the values held while it is read. Makes no JSON, no header block and no
    text over 400 characters."""
    pieces = draw(st.lists(_piece(), min_size=1, max_size=5))
    glues = draw(st.lists(st.sampled_from(_GLUE), min_size=len(pieces), max_size=len(pieces)))
    held = draw(st.lists(st.sampled_from(MIXED_HELD), max_size=3, unique=True))
    return "".join(p + g for p, g in zip(pieces, glues, strict=True)).rstrip(), held


_SESSION_NAMES = ("sid_1=", "sid=", "session=", "SESSIONID=", "qbt_sid_1234=", "cookie: sid=")
_SESSION_LOGINS = ("user:hunter2x@", "jsmith:Tok3nValue9@", "u:p@", "admin:Zq7xW9pLmN2vB4@")
_SESSION_HOSTS = (
    "192.0.2.1",
    "198.51.100.9:8080",
    "[2001:db8::1]",
    "nas.example.com",
    "[2001:db8::1]:80",
)
_SEPARATORS = (",", ";", "|", "%26", "&", " ", ", ", "%3B", "\u0026")
_SECRET_NAMES = ("apikey: ", "apikey=", "password=", "token: ", "api_key = ", "secret=", "Bearer ")
_SECRET_VALUES = (
    "Zq9xK2mP7vL4",
    "Zq9xK2mP7vL4&Wy4tRb8nQe3s",
    "a1B2c3D4e5F6;g7H8",
    "hunter2x|Tok3nValue9",
)


@st.composite
def session_texts(draw: st.DrawFn) -> tuple[str, list[str]]:
    """A session value that holds a login (``sid_1=user:pw@192.0.2.1``), then a separator, then 1
    to 3 keys or passwords by name whose value may hold a separator (``&``, ``;``, ``|``), also
    with a login in the value of one of the keys, and the values held while it is read. The form
    of #550: the masker took the name of the key into the marker of the value before it."""
    login = draw(st.sampled_from(_SESSION_LOGINS))
    host = draw(st.sampled_from(_SESSION_HOSTS))
    pieces = [draw(st.sampled_from(_SESSION_NAMES)) + login + host]
    for _ in range(draw(st.integers(1, 3))):
        pieces.append(draw(st.sampled_from(_SEPARATORS)))
        pieces.append(draw(st.sampled_from(_SECRET_NAMES)))
        value = draw(st.sampled_from(_SECRET_VALUES))
        if draw(st.integers(0, 5)) == 0:
            value = draw(st.sampled_from(_SESSION_LOGINS)) + draw(st.sampled_from(_SESSION_HOSTS))
        pieces.append(value)
    held = draw(st.lists(st.sampled_from(MIXED_HELD), max_size=3, unique=True))
    return "".join(pieces), held


# --- links with a key or a login in them (links.py, logins.py, release_names.py) -----------------

_CONSONANTS = "bgjqz"
# The alphabet of a base32 key, with its vowels three times as likely as they are: a key of
# capitals that has a vowel in every 4 letters or so is the kind that once read as a word (#444).
_BASE32_WORDLIKE = string.ascii_uppercase + "AEIOU" * 3 + "234567"
# The numbers in a link: digits that no RARE character is, so a piece of a key is not a number.
_IDS = ("1", "2", "10", "12", "120", "2021", "1001")
_HEX = "0123456789abcdef"


@st.composite
def keys(draw: st.DrawFn) -> str:
    """A key that links.py documents it hides in the path of a download link: 32 to 40 hex digits,
    20 to 32 capitals and digits 2 to 7 (base32, at least 6 letters, with more vowels than a
    random one has), or 16 characters or more of RARE characters with a run of 4 to 6 lower-case
    consonants in them, which no word has, and 2 digits or more. Makes no key under 16
    characters, none that reads as words, and none with a ``-`` or ``_`` in it."""
    kind = draw(st.sampled_from(["hex", "base32", "mixed", "mixed"]))
    if kind == "hex":
        return draw(st.text(_HEX, min_size=32, max_size=40))
    if kind == "base32":
        return "".join(
            draw(
                st.lists(st.sampled_from(_BASE32_WORDLIKE), min_size=20, max_size=32).filter(
                    lambda k: sum(c.isalpha() for c in k) >= 6
                )
            )
        )
    first = draw(st.text(RARE, min_size=0, max_size=8))
    run = draw(st.text(_CONSONANTS, min_size=4, max_size=6))
    least = max(0, 16 - len(first) - len(run))
    last = draw(st.text(RARE, min_size=least, max_size=max(10, least)))
    key = first + run + last
    # A random key of 16 characters or more has digits in it. One of two letters only, such as
    # BbbBbbBbbbbbBbbb, reads as words in capitals and is left shown by design.
    return key if sum(c.isdigit() for c in key) >= 2 else key[:-2] + "37"


@st.composite
def names(draw: st.DrawFn, least: int = 3, most: int = 12) -> str:
    """A user name or a password for an IPTV link: RARE characters, at least ``least``. Makes none
    with punctuation in it."""
    return draw(st.text(RARE, min_size=least, max_size=most))


_SCHEMES = ("https://", "http://", "HTTP://", "//", "")
# Hosts with an address in their name hide it as a label (``[REDACTED-IP].nip.io``): the rules for
# links read the name that is left.
_NAMED_ADDRESSES = (
    "192.0.2.19.nip.io:8080",
    "tv.192.0.2.5.example.net",
    "2001-db8--1.sslip.io",
    "198-51-100-9.example.org:9091",
)
_LINK_HOSTS = (
    *HOSTS,
    "tv.example.net:8080",
    "192.0.2.19:9091",
    "[2001:db8::1]:9091",
    *_NAMED_ADDRESSES,
)
_DOWNLOADS = ("download", "torrent", "rss", "dl", "d", "rssdownload.php", "getrss", "torrents")
_BEFORE = (
    *("", "", "GET ", "url=", "Location: ", '"', "'", "(", "<", "[", 'href="', "x "),
    *("[REDACTED] ", "[REDACTED-USER-1]@", "[REDACTED-IP] "),
)
_AFTER = ("", "", " HTTP/1.1", '"', "'", ")", ">", "]", " tail", ", ok", ".", ",", "&amp;x=1")
BENIGN += " " + " ".join((*_BEFORE, *_AFTER)).casefold()


def _escaped(link: str, how: str) -> str:
    """``link`` as a log or a JSON body writes it: plain, percent-encoded (once or twice),
    JSON-escaped (once or twice) or as a query value of another link."""
    if how == "percent":
        return quote(link, safe="")
    if how == "percent twice":
        return quote(quote(link, safe=""), safe="")
    if how == "json":
        return link.replace("/", "\\/")
    if how == "json twice":
        return link.replace("/", "\\\\/")
    if how == "nested":
        return "https://r.example/go?u=" + link
    if how == "nested, percent":
        return "https://r.example/go?u=" + quote(link, safe="")
    if how == "json string":
        return json.dumps({"url": link})
    return link


FORMS = ("plain", "plain", "percent", "percent twice", "json", "json twice", "nested",
         "nested, percent", "json string")  # fmt: skip


@st.composite
def download_links(draw: st.DrawFn) -> tuple[str, str]:
    """A tracker's download link with a key in its path or its query (``/download/12/KEY``,
    ``/rss/KEY/12.torrent``, ``?passkey=KEY``), a scheme or none, written plain, percent-encoded,
    JSON-escaped, nested in another link's query, in quotes, with text before and after. Returns
    the text and the key. Makes no link that has no word of a download in its path, no encoded
    link without a scheme."""
    key = draw(keys())
    shape = draw(st.sampled_from(["last", "middle", "query", "two"]))
    word = draw(st.sampled_from(_DOWNLOADS))
    number = draw(st.sampled_from(_IDS))
    path = {
        "last": f"/{word}/{number}/{key}",
        "middle": f"/{word}/{key}/{number}.torrent",
        "query": f"/{word}/{number}?passkey={key}",
        "two": f"/{word}/{number}/{key}?x=1",
    }[shape]
    host = draw(st.sampled_from(_LINK_HOSTS))
    link = draw(st.sampled_from(_SCHEMES)) + host + path
    link = _escaped(link, draw(st.sampled_from(FORMS)))
    return draw(st.sampled_from(_BEFORE)) + link + draw(st.sampled_from(_AFTER)), key


@st.composite
def login_links(draw: st.DrawFn) -> tuple[str, list[str]]:
    """An IPTV link with a login in it: ``/live/USER/PASSWORD/12345.ts`` (also ``movie``,
    ``series``, ``timeshift``) or a query with a user name and a password parameter (in either
    order, joined by ``&``, ``&amp;``, ``%26`` or ``\\u0026``), written plain, percent-encoded,
    JSON-escaped or nested. Returns the text and the user name and the password. Makes no link
    with a path of the form ``/USER/PASSWORD/N`` and no word besides the four."""
    user, password = draw(names()), draw(names(4, 14))
    host = draw(st.sampled_from(_LINK_HOSTS))
    schemes = _SCHEMES
    if draw(st.booleans()):
        word = draw(st.sampled_from(["live", "movie", "series", "timeshift"]))
        stream = (
            f"{draw(st.sampled_from(_IDS))}{draw(st.sampled_from(['', '.ts', '.m3u8', '.mkv']))}"
        )
        rest = "/60/2021-01-02:10-00/5.ts" if word == "timeshift" else f"/{stream}"
        path = f"/{word}/{user}/{password}{rest}"
        link = draw(st.sampled_from(schemes)) + host + path
    else:
        first, second = (
            f"{draw(st.sampled_from(['username', 'user', 'login']))}={user}",
            (f"{draw(st.sampled_from(['password', 'pwd', 'pass']))}={password}"),
        )
        if draw(st.booleans()):
            first, second = second, first
        glue = draw(st.sampled_from(["&", "&amp;", "%26", "\\u0026", ";", "%3B", "&amp%3B"]))
        link = (
            draw(st.sampled_from(schemes))
            + host
            + "/get.php?"
            + (first + glue + second + draw(st.sampled_from(["", "&type=m3u_plus"])))
        )
    link = _escaped(link, draw(st.sampled_from(FORMS)))
    return draw(st.sampled_from(_BEFORE)) + link + draw(st.sampled_from(_AFTER)), [user, password]


@st.composite
def hosts_among_releases(draw: st.DrawFn) -> tuple[str, list[str]]:
    """A text of release names and host names, apart or joined by ``_`` or ``/``, where each
    host name is 2 to 4 labels of RARE characters and a last label of letters. Returns the text and
    the labels. Makes no host name with a release's sign (a year, a resolution, an episode) in
    it, and none joined to a release by a dot or a hyphen, which can't be told from a title."""
    count = draw(st.integers(1, 3))
    labels: list[str] = []
    parts: list[str] = []
    for _ in range(count):
        own = draw(st.lists(st.text(RARE, min_size=2, max_size=8), min_size=1, max_size=3))
        labels += own
        host = ".".join([*own, draw(st.sampled_from(["net", "org", "example", "com", "tv"]))])
        release = draw(st.sampled_from(RELEASES))
        glue = draw(st.sampled_from([" ", " ", "_", "/", ": ", ", "]))
        parts.append(draw(st.sampled_from([host, release + glue + host, host + glue + release])))
    return draw(st.sampled_from([" ", "\n", " | "])).join(parts), labels


# The words and names that the link strategies write, last, so that the vocabulary is complete.
BENIGN += (
    " "
    + " ".join(
        (
            *_DOWNLOADS,
            *_LINK_HOSTS,
            *_IDS,
            "passkey",
            "torrent",
            "live",
            "movie",
            "series",
            "timeshift",
            ".ts",
            ".m3u8",
            ".mkv",
            "m3u_plus",
            "get.php",
            "username",
            "password",
            "pwd",
            "pass",
            "login",
            "user",
            "api",
            "x=1",
            "type",
            "tail",
            "http",
            "https",
            "go",
            "u",
        )
    ).casefold()
)
