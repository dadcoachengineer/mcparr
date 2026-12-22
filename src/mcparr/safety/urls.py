"""What a URL declares as sensitive, for the shared masker (#333).

An adapter that reads a URL it never returns (a monitor's, a tracker's, any service's) declares
what the URL holds as :class:`~mcparr.safety.masker.Literal` values, so each is masked wherever
it appears in the call's free text. :func:`url_literals` reads a URL by hand, as the redactor
does, and is the one reader every adapter uses. With ``passkeys`` it also reads what a tracker's
URL holds: Uptime Kuma does not ask for that.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterator
from typing import Final
from urllib.parse import unquote, unquote_plus

from mcparr.safety import masker
from mcparr.safety.redact import is_credential_name

# A URL's host and port, after its userinfo: a name in any script or percent-encoded, an IPv4
# address, or an IPv6 one in brackets (its "]" may be missing), then the end or what follows a
# host ("\\" too, which a browser reads as "/").
_HOST: Final = re.compile(r"(?:[^/?#@\\\s\[\]]*|\[[0-9A-Za-z:.%]*\]?)(?::[0-9]*)?(?=[/?#\\]|\Z)")
# An ``@`` that a host follows: the lookahead is the host's own pattern, so it holds where
# ``_HOST.match`` after the ``@`` would.
_AT_HOST: Final = re.compile("@(?=" + _HOST.pattern + ")")
# What separates a URL's parameters, in its query, its fragment or its path.
_PARAMS: Final = re.compile(r"[&;?#]")
# A credential-named parameter's value that is no secret: a flag, or a word a monitor's own path
# uses. Such a value, or one shorter than this, is not declared (#333).
_NOT_A_SECRET: Final = frozenset({"true", "false", "none", "null", "yes", "no", "health"})
_SECRET_FROM: Final = 4
# How deep a URL in a parameter of a URL is read for its own secrets.
_NESTED_URLS: Final = 4
# A run of a URL between two separators of its parameters (an empty one holds nothing).
_PIECE: Final = re.compile(r"[^&;?#]+")
# What may not stand in the user name before the password's colon.
_NOT_IN_USER: Final = re.compile(r"[/?#]")
# What reading costs, in units that are weights, not seconds: a character scanned by the regex
# engine is 1, and the others are set from one machine's measurements, so that about 3 billion
# units take 1 to 3 seconds there. A Python step (a pair, a segment, an ``@``), a character
# decoded, and a character the masker tests one by one.
_SCAN: Final = 1
_STEP: Final = 500
_DECODE: Final = 10
_PER_CHAR: Final = 1500
# The longest URL read for a caller with a budget: a tracker's URL is not this long, and decoding
# one longer takes memory many times its length.
MAX_URL: Final = 1 << 20
# What a read for passkeys may cost when its caller sets no budget (1 to 3 seconds, see _SCAN).
DEFAULT_BUDGET: Final = 3_000_000_000
_CHUNK: Final = 1024


class OverBudget(Exception):
    """A read spent more than its :class:`Budget`: what it declared so far is not all of what
    the URL holds, and is not to be used."""


class Budget:
    """What one call may spend reading URLs, in units of cost (weights, see ``_SCAN``). A
    caller that reads text of another's making gives one to :func:`url_literals` and treats
    :class:`OverBudget` as an answer it can not mask, so that the time and memory of a read are
    bounded whatever the URLs hold (#352). Spent by the characters read, each step of the reader,
    and the characters of each value declared."""

    __slots__ = ("left",)

    def __init__(self, units: int) -> None:
        self.left = units

    def charge(self, units: int) -> None:
        self.left -= units
        if self.left < 0:
            raise OverBudget

    def admit(self, text: str) -> None:
        """Refuse a URL longer than :data:`MAX_URL`."""
        if len(text) > MAX_URL:
            raise OverBudget


def charge(budget: Budget | None, units: int) -> None:
    if budget is not None:
        budget.charge(units)


def url_literals(
    url: str, depth: int = 0, *, passkeys: bool = False, budget: Budget | None = None
) -> Iterator[masker.Literal]:
    """What a URL an adapter reads and never returns holds, masked wherever it stands: its
    password, and each value of a parameter named as a credential's, as written and decoded. Not
    its user name, which waits for the operator's toggle, nor its host, which a monitor's name
    shows as it did before (#333).

    The URL is read by hand, as the redactor reads one, not by :func:`urllib.parse.urlsplit`: a
    password may hold a ``/``, ``?``, ``#`` or ``@`` that a parser takes as the end of the host,
    and a parser refuses some URLs whole. Each ``@`` that a host follows, with no ``/``, ``?`` or
    ``#`` in the user name before it, may end the userinfo, so the password up to each is
    declared: one ``@`` may be the password's own, or the path's or the query's. A parameter is
    read anywhere after the scheme, in the query, the fragment (``#token=``) or the path, split at
    ``&``, ``;``, ``?`` and ``#``. Its value is not declared if it is shorter than 4 characters
    or ``true``, ``false``, ``none``, ``null``, ``yes``, ``no`` or ``health``, in any case,
    counting no default-ignorable character. A parameter's value that is itself a URL, as
    written or decoded, is read the same way, to 4 deep. A value with a percent escape past
    ASCII is decoded as UTF-8 and as Latin-1, and a
    decoding that is no text (invalid UTF-8) is not declared.

    With ``passkeys``, a tracker's URL: it also declares each passkey (see :func:`_passkeys`), at
    every depth.

    Without ``passkeys`` the read takes time in proportion to the URL, but for the passwords it
    declares: one for each ``@`` a host follows, each as long as the text before it, so that many
    ``@`` declare values whose total length grows with the square of the URL's. With ``passkeys``
    it costs more (see :func:`_passkeys`), so it always has a budget: the one given, or
    :data:`DEFAULT_BUDGET`. A read that costs more than its budget, or of a URL longer than
    :data:`MAX_URL`, raises :class:`OverBudget` (#352)."""
    if passkeys and budget is None:
        budget = Budget(DEFAULT_BUDGET)
    if budget is not None:
        budget.admit(url)
    charge(budget, _SCAN * len(url))
    _, scheme, rest = url.partition("://")
    if not scheme:
        return
    for password in _passwords(rest, budget):
        for value in readings(password, unquote):
            charge(budget, _DECODE * len(value) + _STEP)
            yield masker.Literal(value, masker.Category.CREDENTIAL)
    for found in _PIECE.finditer(rest):
        pair = found.group()
        name, _, raw = pair.partition("=")
        if not raw:
            continue
        charge(budget, _DECODE * len(raw) + _STEP)
        forms = readings(raw, unquote_plus)
        if depth < _NESTED_URLS:
            for nested in forms:
                yield from url_literals(nested, depth + 1, passkeys=passkeys, budget=budget)
        if not is_credential_name(unquote_plus(name)):
            continue
        # Its length, and what it reads as, are of the value without the characters masked as
        # not there: "%C2%ADhealth" is "health". A value of 7 or more is neither short nor a
        # word of the list, so no more is counted.
        decoded = _visible(unquote_plus(raw), _SECRET_LONG, budget)
        if len(decoded) < _SECRET_FROM or decoded.casefold() in _NOT_A_SECRET:
            continue
        for value in forms:
            charge(budget, _DECODE * len(value) + _STEP)
            yield masker.Literal(value, masker.Category.CREDENTIAL)
    if passkeys:
        yield from _passkeys(rest, budget)


# A value this long, counting no ignorable character, is no flag or word of the list.
_SECRET_LONG: Final = 7


def _visible(text: str, limit: int, budget: Budget | None) -> str:
    """The first ``limit`` characters of ``text`` that the masker does not read as not there, or
    all of them if there are fewer."""
    shown: list[str] = []
    looked = 0
    for char in text:
        looked += 1
        if looked % _CHUNK == 0:
            charge(budget, _PER_CHAR * _CHUNK)
        if not masker.ignorable(char):
            shown.append(char)
            if len(shown) >= limit:
                break
    charge(budget, _PER_CHAR * (looked % _CHUNK))
    return "".join(shown)


def _passwords(rest: str, budget: Budget | None) -> Iterator[str]:
    """Each text that may be a password: what stands between the first ``:`` and each ``@`` that
    a host follows, if no ``/``, ``?`` or ``#`` stands before the colon. The first colon ends the
    user name for every ``@`` after it, so it is looked for once."""
    colon = rest.find(":")
    if colon < 0 or _NOT_IN_USER.search(rest, 0, colon):
        return
    for found in _AT_HOST.finditer(rest, colon + 2):
        charge(budget, _STEP + _DECODE * (found.start() - colon))
        yield rest[colon + 1 : found.start()]


# A tracker's passkey: this long whatever it holds, or this long with a letter and a digit.
_PASSKEY_ANY: Final = 16
_PASSKEY_MIXED: Final = 8


def _is_passkey(decoded: str) -> bool:
    if len(decoded) >= _PASSKEY_ANY:
        return True
    return (
        len(decoded) >= _PASSKEY_MIXED
        and any(c.isalpha() for c in decoded)
        and any(c.isdecimal() for c in decoded)
    )


def _starts(rest: str) -> Iterator[int]:
    """Where a host may start: at the start of ``rest``, and after each ``@``."""
    yield 0
    for found in _AT_HOST.finditer(rest):
        yield found.end()


def _passkeys(rest: str, budget: Budget | None = None) -> Iterator[masker.Literal]:
    """What a tracker's URL (after its scheme) holds in its own place, as a credential: each path
    segment, and each parameter's value whatever its name, of 16 or more characters, or of 8 or
    more with a letter and a digit, as written and decoded. Length and letters are counted on
    the decoded value, without the characters masked as not there. The host and port are never
    one, and a word such as ``announce``, ``scrape`` or ``tracker.php`` is too short to be.

    Each ``@`` that a host follows may end the userinfo, so what follows each is read as a path
    and a query, as is the text from the start where no userinfo is. That is the text after each
    such ``@`` again, so a URL of many ``@`` costs the square of its length: the budget stops it
    (#352)."""
    seen: set[str] = set()
    for start in _starts(rest):
        charge(budget, _STEP)
        host = _HOST.match(rest, start)
        if host is None:
            continue
        charge(budget, _SCAN * (len(rest) - host.end()))
        for found in _PIECE.finditer(rest, host.end()):
            piece = found.group()
            charge(budget, _STEP * (piece.count("/") + 1) + _DECODE * len(piece))
            head, equals, value = piece.partition("=")
            # Before a "=", the last of the path is the parameter's name, and the value is read
            # whole, whatever it holds. One segment is held back, to know if it is the last.
            held: str | None = None
            for segment in _split(head):
                if held is not None:
                    yield from _candidate(unquote, held, seen, budget)
                held = segment
            if not equals and held is not None:
                yield from _candidate(unquote, held, seen, budget)
            if equals:
                yield from _candidate(unquote_plus, value, seen, budget)


def _split(text: str, separator: str = "/") -> Iterator[str]:
    """``text.split(separator)``, one part at a time."""
    start = 0
    while (end := text.find(separator, start)) >= 0:
        yield text[start:end]
        start = end + 1
    yield text[start:]


def _candidate(
    unquoted: Callable[..., str], raw: str, seen: set[str], budget: Budget | None
) -> Iterator[masker.Literal]:
    """``raw`` as a passkey, if it is one and has not been read."""
    if not raw or raw in seen:
        return
    seen.add(raw)
    charge(budget, _DECODE * len(raw) + _STEP)
    decoded = _visible(unquoted(raw), _PASSKEY_ANY, budget)
    if _is_passkey(decoded):
        for form in readings(raw, unquoted):
            charge(budget, _DECODE * len(form) + _STEP)
            yield masker.Literal(form, masker.Category.CREDENTIAL)


# A percent escape of a byte past ASCII, which UTF-8 and Latin-1 read differently.
_PAST_ASCII: Final = re.compile(r"%[89A-Fa-f][0-9A-Fa-f]")


def readings(raw: str, unquoted: Callable[..., str]) -> list[str]:
    """``raw`` as written and decoded: as UTF-8, and as Latin-1 too where it has an escape past
    ASCII. A decoding that is no text (a byte no character reads from) is left out; a U+FFFD
    that is written, or escaped as valid UTF-8, is a character of the secret and stays."""
    read: list[str] = []
    for encoding in ("utf-8", "latin-1") if _PAST_ASCII.search(raw) else ("utf-8",):
        try:
            read.append(unquoted(raw, encoding=encoding, errors="strict"))
        except UnicodeDecodeError:
            continue
    return list(dict.fromkeys([raw, *read]))
