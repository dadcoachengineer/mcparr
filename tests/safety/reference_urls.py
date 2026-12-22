"""The reader of a URL's sensitive values as it stood at 285f88f, before #352: the reference that
the linear one (:mod:`mcparr.safety.urls`) is compared against, to declare the same values in the
same order. Its time grows with the square of a URL with many ``@``: it is for tests of short
URLs only.

What a URL declares as sensitive, for the shared masker (#333).

An adapter that reads a URL it never returns (a monitor's, a tracker's) declares what the URL
holds as :class:`~mcparr.safety.masker.Literal` values, so each is masked wherever it appears in
the call's free text. :func:`url_literals` reads a URL by hand, as the redactor does, and is the
one reader every adapter uses. With ``passkeys`` it also reads what a tracker's URL holds: Uptime
Kuma does not ask for that.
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
# What separates a URL's parameters, in its query, its fragment or its path.
_PARAMS: Final = re.compile(r"[&;?#]")
# A credential-named parameter's value that is no secret: a flag, or a word a monitor's own path
# uses. Such a value, or one shorter than this, is not declared (#333).
_NOT_A_SECRET: Final = frozenset({"true", "false", "none", "null", "yes", "no", "health"})
_SECRET_FROM: Final = 4
# How deep a URL in a parameter of a URL is read for its own secrets.
_NESTED_URLS: Final = 4


def url_literals(url: str, depth: int = 0, *, passkeys: bool = False) -> Iterator[masker.Literal]:
    """What a monitor's URL holds that is masked wherever it stands: its password, and each value
    of a parameter named as a credential's, as written and decoded. Not its user name, which
    waits for the operator's toggle, nor its host, which a monitor's name shows as it did before
    (#333).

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
    every depth."""
    _, scheme, rest = url.partition("://")
    if not scheme:
        return
    for at in (i for i, char in enumerate(rest) if char == "@"):
        user, colon, password = rest[:at].partition(":")
        if colon and password and _HOST.match(rest, at + 1) and not any(c in user for c in "/?#"):
            for value in readings(password, unquote):
                yield masker.Literal(value, masker.Category.CREDENTIAL)
    for pair in _PARAMS.split(rest):
        name, _, raw = pair.partition("=")
        if not raw:
            continue
        forms = readings(raw, unquote_plus)
        if depth < _NESTED_URLS:
            for nested in forms:
                yield from url_literals(nested, depth + 1, passkeys=passkeys)
        if not is_credential_name(unquote_plus(name)):
            continue
        # Its length, and what it reads as, are of the value without the characters masked as
        # not there: "%C2%ADhealth" is "health".
        decoded = "".join(c for c in unquote_plus(raw) if not masker.ignorable(c))
        if len(decoded) < _SECRET_FROM or decoded.casefold() in _NOT_A_SECRET:
            continue
        for value in forms:
            yield masker.Literal(value, masker.Category.CREDENTIAL)
    if passkeys:
        yield from _passkeys(rest)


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


def _passkeys(rest: str) -> Iterator[masker.Literal]:
    """What a tracker's URL (after its scheme) holds in its own place, as a credential: each path
    segment, and each parameter's value whatever its name, of 16 or more characters, or of 8 or
    more with a letter and a digit, as written and decoded. Length and letters are counted on
    the decoded value, without the characters masked as not there. The host and port are never
    one, and a word such as ``announce``, ``scrape`` or ``tracker.php`` is too short to be.

    Each ``@`` that a host follows may end the userinfo, so what follows each is read as a path
    and a query, as is the text from the start where no userinfo is."""
    starts = [0, *(i + 1 for i, char in enumerate(rest) if char == "@")]
    seen: set[str] = set()
    for start in starts:
        host = _HOST.match(rest, start)
        if host is None:
            continue
        for piece in _PARAMS.split(rest[host.end() :]):
            head, equals, value = piece.partition("=")
            segments = head.split("/")
            # Before a "=", the last of the path is the parameter's name, and the value is read
            # whole, whatever it holds.
            candidates: list[tuple[Callable[..., str], str]] = [
                (unquote, s) for s in (segments[:-1] if equals else segments)
            ]
            if equals:
                candidates.append((unquote_plus, value))
            for unquoted, raw in candidates:
                if not raw or raw in seen:
                    continue
                seen.add(raw)
                decoded = "".join(c for c in unquoted(raw) if not masker.ignorable(c))
                if _is_passkey(decoded):
                    for form in readings(raw, unquoted):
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
