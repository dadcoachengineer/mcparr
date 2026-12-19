"""Value-shape redaction of free text (PRD rule R4).

Structured results are projected by allowlist; this redactor is the backstop for free text (log
lines, error bodies). It replaces, in this order:

0. during a tool call, the values of the credentials MCParr holds (:class:`HeldSecrets`): a
   credential that an app writes back, such as a password in its log of a failed login, has no
   shape to match. They are removed before anything else, and before the text is cut, each found
   as written and with the characters a fence removes taken out (#167);

1. credential-bearing headers (``Authorization``, ``Cookie``, ``X-Api-Key``, ``X-Plex-Token`` and
   similar), in ``Name: value`` form and in double- or single-quoted key forms;
2. user information in a URL (``scheme://user:password@``);
3. whole tracker URLs: any URL whose text holds ``announce`` or ``scrape``, plain or
   percent-encoded (as in a magnet link's ``tr=`` parameter);
4. JSON Web Tokens;
5. secret parameters: a name that ends in ``apikey``, ``token``, ``passkey``, ``password`` and
   similar (so ``MY_API_KEY`` and ``SONARR__AUTH__APIKEY`` count), followed by ``=``, ``:`` or
   their percent-encoded forms, in query strings, ``name=value`` text and quoted key forms, an
   authorization scheme word before the value (``token=Bearer x``) included;
6. bearer credentials anywhere (``Bearer x``), when the value looks like a credential (a digit, a
   symbol between letters, base64 padding, or 24 or more letters), so prose such as "Bearer
   authentication failed" is left intact;
7. email addresses;
8. IPv6 (IPv4-mapped included) and IPv4 addresses (an IPv4 address is four whole numbers from 0
   to 255 with no further ``.digit`` part on either side, so a version such as ``4.0.20.3014`` is
   left intact);
9. long hexadecimal runs (32 or more) and random-looking token runs (20 or more letters and
   digits, mixing upper case, lower case and digits, changing class on at least a third of the
   characters, so a release name such as ``Spider-Man-No-Way-Home-2021-1080p`` is left intact).
10. a value after a marker and an ``=`` (``[REDACTED] = x``), which a scheme word that took a
    key's name as its value leaves behind.

Every pattern is bounded, possessive, or followed by nothing that can fail (a long hex or token
run), so redaction takes time linear in the input, and input longer than ``max_length`` is cut
first. It over-redacts rather than under-redacts: it is a
backstop, not a parser. Known gaps, which structured projection (not this redactor) must cover:

- an unquoted number as a JSON credential value;
- a credential in its own argv element (``"--apikey", "x"``);
- names it does not know (``pass``, ``--password x``), and a name run onto more than 64 other
  name characters (``aaaa…apikey=x``);
- an unkeyed ``Bearer`` value of letters only, under 24, with no padding;
- values holding spaces or ``& ; , #`` when unquoted;
- double-encoded URLs, short base64 and PEM bodies;
- a passkey in a URL that is not an announce URL, unless it is hex or random-looking;
- an announce URL with more than 2048 characters before ``announce`` or ``scrape``, which is not
  found as one; its parts are still redacted by shape.
"""

from __future__ import annotations

import ipaddress
import itertools
import json
import re
from collections.abc import Iterable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from typing import Final
from urllib.parse import quote, quote_plus

from mcparr.safety.fence import (
    MARKUP_ESCAPES,
    clean_text,
    strip_invisible,
    strip_invisible_map,
)

REDACTED: Final = "[REDACTED]"
REDACTED_URL: Final = "[REDACTED-URL]"
REDACTED_EMAIL: Final = "[REDACTED-EMAIL]"
REDACTED_IP: Final = "[REDACTED-IP]"
TRUNCATED: Final = "…[truncated before redaction]"
DEFAULT_MAX_LENGTH: Final = 65536
# What a held value is replaced by while service text is still being redacted: letters only, so the
# shape patterns read the text around it as they would the value, and mask that shape whole, unless
# the value supplied something the shape depends on (such as an "@", digits, mixed case, hex, the
# start of a JWT, a boundary, or length; some limits have room for one mark, see mark_room). Then
# the rest of the shape may be left, never the value. :func:`redact` turns it into the marker last.
HELD_MARK: Final = "zqmcparrheldzq"


def mark_room(chars: str, least: int, most: int) -> str:
    """A regex repeat of ``[chars]``, ``least`` to ``most`` long, with room for one held value's
    mark: a part that holds a mark may be as much longer as the mark is, so a part within its
    limit as written is within it with the mark in place of a held value. A part with no mark
    keeps its limit. ``chars`` is a character class's body, and must take in the mark's letters.
    The two cases exclude each other, so a repeated part has one way to match, not two."""
    mark_ahead = rf"[{chars}]{{0,{most}}}{HELD_MARK}"
    return (
        rf"(?:(?={mark_ahead})[{chars}]{{{least},{most + len(HELD_MARK)}}}"
        rf"|(?!{mark_ahead})[{chars}]{{{least},{most}}})"
    )


_HEADER_NAMES: Final = (
    r"authorization|proxy-authorization|cookie|set-cookie|x-api-key|x-plex-token|x-auth-token|"
    r"x-emby-authorization|x-emby-token|x-mediabrowser-token"
)
# A credential parameter is any name ending in one of these, so prefixes such as MY_ or
# SONARR__AUTH__ are covered.
_CREDENTIAL_SUFFIXES: Final = (
    r"api[_-]?key|api[_-]?token|access[_-]?token|refresh[_-]?token|auth[_-]?token|token|"
    r"pass[_-]?key|auth[_-]?key|torrent[_-]?pass|password|passwd|pwd|secret|"
    r"session[_-]?id|sess[_-]?id|sid|cookie|key|auth|authorization|activation[_-]?bytes"
)
# A scheme word before a credential (``token=Bearer x``) is part of the value. Bearer, Basic and
# ApiKey always carry one value. Digest, Token and MediaBrowser may carry parameters instead
# (``MediaBrowser Token="x"``): when a ``key=`` follows one of them, the same pass redacts that
# key on its own. A key's ``=`` is followed by a quote, letter or digit, so base64 padding is not
# a key. Spaces and tabs only: a scheme word never ends a line.
_AUTH_SCHEME: Final = (
    r"(?:(?:bearer|basic|apikey)[ \t]{1,64}"
    r"|(?:digest|token|mediabrowser)[ \t]{1,64}"
    r"(?![A-Za-z0-9_.-]{1,64}[ \t]{0,8}=[\"'A-Za-z0-9]))?"
)
_NAME_CHARS: Final = r"A-Za-z0-9_.-"
_SEP: Final = r"(?:\s{0,8}(?:[=:]|%3[DdAa])\s{0,8})"
_QUOTED_VALUE: Final = r"""(?:"(?:[^"\\\n]|\\.){0,4096}"|'(?:[^'\\\n]|\\.){0,4096}')"""
_PLAIN_VALUE: Final = r"""(?:[^\s&;,"'#%]|%(?!26|3[Bb])[0-9A-Fa-f]{2}){1,4096}"""

_HEADER_KEYED: Final = re.compile(
    rf"""(?i)((["'])(?:{_HEADER_NAMES})\2\s{{0,8}}:\s{{0,8}}){_QUOTED_VALUE}"""
)
_HEADER_PLAIN: Final = re.compile(
    rf"(?i)(?<![{_NAME_CHARS}])((?:{_HEADER_NAMES})\s{{0,8}}:)[^\r\n]{{1,8192}}"
)
_URL_USERINFO: Final = re.compile(
    rf"(?i)(?<![a-z0-9+.-])([a-z][a-z0-9+.-]{{0,31}}://){mark_room(r'^/\s@', 1, 256)}@"
)
# A tracker URL's span ends before the next URL's scheme, so in a joined list (``,``, ``;``, ``|``)
# each URL is matched on its own and none is swallowed by the one before. A URL that is the value
# of one of its query parameters (``?next=https://...``) is part of it, and is taken with it,
# however deep (#4); so is a magnet's next ``&tr=`` URL, which is redacted either way.
_SCHEME: Final = r"(?:https?|udp|wss?)"
_URL_CHAR: Final = rf"""(?:(?!{_SCHEME}://)[^\s"'<>])"""
_URL_CHAR_ENCODED: Final = rf"""(?:(?!{_SCHEME}%3A%2F%2F)[^\s"'<>&])"""
# After ``announce``, the rest of the URL and each nested URL are read to their end, possessively:
# a cap there would cut a secret's shape in two and leave its tail (#4). A span stops at every
# scheme and takes nothing back, so each character is read once.
_TRACKER_URL: Final = re.compile(
    rf"(?i){_SCHEME}://{_URL_CHAR}{{0,2048}}?(?:announce|scrape){_URL_CHAR}*+"
    rf"(?:(?<==){_SCHEME}://{_URL_CHAR}*+)*+"
)
_TRACKER_URL_ENCODED: Final = re.compile(
    rf"(?i){_SCHEME}%3A%2F%2F{_URL_CHAR_ENCODED}{{0,2048}}?(?:announce|scrape)"
    rf"{_URL_CHAR_ENCODED}*+"
    rf"(?:(?<=%3D){_SCHEME}%3A%2F%2F{_URL_CHAR_ENCODED}*+)*+"
)
# A span that ends inside a credential key's text, with the key's value going on past it (after a
# space, a quote, or a "<" or ">" that a plain value holds and a URL does not), gives the key's
# credential suffix back: the span stops before it, and the key passes find it and its value, as
# they did when a shorter span left the key outside (#4). What is given back is only a suffix
# such as ``password``, never the name before it, and it takes nothing a later pass reads.
_SEPARATOR: Final = re.compile(r"(?i)[=:]|%3[DA]")
_SEPARATOR_AT_END: Final = re.compile(r"(?i)(?:[=:]|%3[DA])\Z")
_SCHEME_WORD_AT_END: Final = re.compile(r"(?i)(?:bearer|basic|apikey|digest|token|mediabrowser)\Z")


def _reversed_suffixes() -> re.Pattern[str]:
    """The credential suffixes, each written backwards and the longest first: matched at the
    start of a key's reversed text, they find the longest suffix it ends with in one try."""
    parts = []
    for suffix in _CREDENTIAL_SUFFIXES.split("|"):
        pieces = suffix.split("[_-]?")
        parts.append("[_-]?".join(piece[::-1] for piece in reversed(pieces)))
    parts.sort(key=lambda part: len(part.replace("[_-]?", "_")), reverse=True)
    return re.compile("(?i)(?:" + "|".join(parts) + ")")


_SUFFIX_REVERSED: Final = _reversed_suffixes()
_VALUE_STOP: Final = re.compile(r"(?i)[&;,#]|%26|%3B")
_SEPARATOR_AFTER_SPACE: Final = re.compile(r"(?i)\s{0,8}(?:[=:]|%3[DA])")
_LONGEST_SUFFIX: Final = 16
_TAIL: Final = 128


def _key_start(text: str, at: int) -> int | None:
    """Where the credential suffix that ends at ``at`` starts (the longest, such as ``password``
    or ``api_key``), or None. Only the suffix is given back: it is all the key passes need, and
    the name before it may be part of the URL (``…/0123abcd…key=``). A suffix holds only letters,
    ``_`` and ``-``, so it never runs back over a scheme or a value's stop."""
    suffix = _SUFFIX_REVERSED.match(text[max(0, at - _LONGEST_SUFFIX) : at][::-1])
    return None if suffix is None else at - suffix.end()


def _span_end(text: str, start: int, end: int) -> int:
    """Where the tracker URL matched at ``text[start:end]`` is to end: before a credential key
    whose value goes on past ``end``, or at ``end``."""
    if end >= len(text):
        return end
    after = text[end]
    if after.isspace() or after in "\"'":
        tail = text[max(start, end - _TAIL) : end]
        cut = end
        sep = None
        # A scheme word only after a separator: alone, ``token`` and ``apikey`` are keys.
        if after in " \t" and (word := _SCHEME_WORD_AT_END.search(tail)):
            at = end - (len(tail) - word.start())
            sep = _SEPARATOR_AT_END.search(text[max(start, at - 3) : at])
            if sep is not None:
                cut = at
        if sep is None:
            sep = _SEPARATOR_AT_END.search(text[max(start, cut - 3) : cut])
        if sep is None and (cut != end or not _SEPARATOR_AFTER_SPACE.match(text, end)):
            return end
        key = _key_start(text, cut - len(sep.group()) if sep else cut)
        # A scheme word after a key that is not a credential's: the word and its value are
        # still a credential (``x:Bearer v``), for the bearer pass.
        return key if key is not None else cut
    if after in "<>":
        span = text[start:end]
        stops = [m.end() for m in _VALUE_STOP.finditer(span)]
        run = stops[-1] if stops else 0
        for sep in _SEPARATOR.finditer(span, run):
            key = _key_start(text, start + sep.start())
            if key is not None:
                return key
    return end


def _tracker_urls(pattern: re.Pattern[str], text: str) -> str:
    """``text`` with each tracker URL ``pattern`` finds replaced by the URL marker."""
    shown: list[str] = []
    done = 0
    for match in pattern.finditer(text):
        start, end = match.span()
        shown.append(text[done:start])
        shown.append(REDACTED_URL)
        done = _span_end(text, start, end)
    shown.append(text[done:])
    return "".join(shown)


_JWT: Final = re.compile(
    r"(?<![A-Za-z0-9_-])eyJ[A-Za-z0-9_-]{8,4096}\.[A-Za-z0-9_-]{8,4096}"
    r"\.[A-Za-z0-9_-]{0,4096}"
)
# Names that end like a credential but hold an identifier (Plex's ratingKey, Tautulli's
# session_key) or nothing secret at all.
_NOT_SECRET: Final = re.compile(
    r"(?i)(?<![A-Za-z0-9])(?:rating[_-]?key|session[_-]?key|hot[_-]?key|monkey|primary[_-]?key|"
    r"sort[_-]?key|parent[_-]?rating[_-]?key|grandparent[_-]?rating[_-]?key)[\"']?\s*(?:[=:]|%3[DdAa])"
)
_SECRET_KEYED: Final = re.compile(
    rf"""(?i)((["'])[{_NAME_CHARS}]{{0,64}}(?:{_CREDENTIAL_SUFFIXES})\2{_SEP}){_QUOTED_VALUE}"""
)
_SECRET_PARAM: Final = re.compile(
    rf"""(?i)(?<![{_NAME_CHARS}])([{_NAME_CHARS}]{{0,64}}(?:{_CREDENTIAL_SUFFIXES}){_SEP})"""
    rf"""{_AUTH_SCHEME}(?:{_QUOTED_VALUE}|{_PLAIN_VALUE})"""
)
# A bearer credential anywhere in text, keyed or not. Unkeyed, the word "bearer" is also plain
# English ("Bearer authentication failed"), so the value must look like a credential: a digit, a
# symbol between letters, base64 padding, or 24 or more letters.
_BEARER: Final = re.compile(
    r"(?i)(?<![A-Za-z0-9_-])(bearer[ \t]{1,64})"
    r"(?=[A-Za-z._~+/=-]{0,4096}[0-9]"
    r"|[A-Za-z0-9]{1,4096}[._~+/]{1,64}[A-Za-z0-9]"
    r"|[A-Za-z0-9+/]{7,4096}={1,3}(?![A-Za-z0-9_~+/=-])"
    r"|[A-Za-z]{24}"
    # A held value's mark: the value it stands in for was taken as a credential already; not in
    # a value that runs into an "@", an email address the email pattern masks whole.
    rf"|(?![A-Za-z0-9._~+/=-]{{0,4096}}+@)[A-Za-z0-9._~+/=-]{{0,4096}}{HELD_MARK})"
    r"[A-Za-z0-9._~+/=-]{8,4096}"
)
# Run last, on text every other pass has redacted: a value after a marker and an "=" is redacted
# too. A scheme word can take a key's name as its value (in ``auth=Token token = x`` the value is
# ``token``), leaving the key's own value after the marker. Since this pass only replaces text in
# what the others left, it can only remove more.
_AFTER_MARKER: Final = re.compile(
    rf"({re.escape(REDACTED)}[ \t]{{0,8}}=[ \t]{{0,8}})(?:{_QUOTED_VALUE}|{_PLAIN_VALUE})"
)
_EMAIL: Final = re.compile(
    rf"(?<![A-Za-z0-9._%+-]){mark_room('A-Za-z0-9._%+-', 1, 64)}@"
    rf"{mark_room('A-Za-z0-9-', 1, 63)}(?:\.{mark_room('A-Za-z0-9-', 1, 63)}){{1,8}}"
)
_IPV6: Final = re.compile(
    r"(?<![0-9A-Za-z:.])("
    r"(?:[0-9A-Fa-f]{0,4}:){2,7}[0-9A-Fa-f]{0,4}"
    r"|(?:[0-9A-Fa-f]{0,4}:){2,6}\d{1,3}(?:\.\d{1,3}){3}"
    r")(?:%[0-9A-Za-z]{1,16})?(?![0-9A-Za-z:]|\.\d)"
)
_IPV4: Final = re.compile(r"(?<!\d)(?<!\d\.)(\d{1,3}(?:\.\d{1,3}){3})(?!\.?\d)")
_LONG_HEX: Final = re.compile(r"(?<![0-9A-Za-z])[0-9A-Fa-f]{32,}(?![0-9A-Za-z])")
_TOKEN_LIKE: Final = re.compile(r"(?<![0-9A-Za-z_-])[0-9A-Za-z_-]{20,}(?![0-9A-Za-z_-])")


def _secret(match: re.Match[str]) -> str:
    if _NOT_SECRET.search(match.group(1)):
        return match.group(0)
    return match.group(1) + REDACTED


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


def _char_class(char: str) -> int:
    if char.isdigit():
        return 0
    return 1 if char.isupper() else 2


def _looks_random(run: str) -> bool:
    if not (
        any(c.isupper() for c in run)
        and any(c.islower() for c in run)
        and any(c.isdigit() for c in run)
    ):
        return False
    changes = sum(
        1
        for a, b in itertools.pairwise(run)
        if a.isalnum() and b.isalnum() and _char_class(a) != _char_class(b)
    )
    return changes * 3 >= len(run)


def _token_like(match: re.Match[str]) -> str:
    # A held value's mark is letters, which would make a run look less random than the text it
    # stands in for: the run is judged without the marks, and each part beside a mark on its own,
    # without the "-" or "_" that joined it to the value.
    run = match.group(0)
    if HELD_MARK not in run:
        return REDACTED if _looks_random(run) else run
    parts = [run.replace(HELD_MARK, ""), *run.split(HELD_MARK)]
    return REDACTED if any(_looks_random(part.strip("_-")) for part in parts) else run


# A held value shorter than this is matched only as a whole word, so a short password does not
# cut ordinary words apart; a longer one is matched wherever it appears.
_WHOLE_WORD_BELOW: Final = 8


def _forms(value: str) -> set[str]:
    """``value`` as an app or MCParr may write it: as is, JSON-escaped, percent-encoded, each with
    the fence's markup escapes, and each in upper and lower case (a hex key shown in capitals).
    Each also as it reads once the redactor or a fence has cleaned it, so a value holding a
    character either removes, or a line break, is still found in text cleaned the same way
    (#167)."""
    written = {
        form
        for base in {value, strip_invisible(value), clean_text(value)}
        for form in (
            base,
            json.dumps(base)[1:-1],
            json.dumps(base, ensure_ascii=False)[1:-1],
            quote(base, safe=""),
            quote(base),
            quote_plus(base, safe=""),
        )
    }
    escaped = written | {form.translate(MARKUP_ESCAPES) for form in written}
    return {f for form in escaped for f in (form, form.upper(), form.lower()) if f}


# What a decoder writes for bytes it cannot read, as a cut inside a character leaves them.
_UNREADABLE: Final = "\ufffd"


def _masked(text: str, spans: Iterable[tuple[int, int]], marker: str = REDACTED) -> str:
    """``text`` with each run of overlapping or touching ``spans`` replaced by one marker."""
    shown: list[str] = []
    done = 0
    for start, end in sorted(spans):
        if end <= done:
            continue
        if start > done or not shown:
            shown.append(text[done:start])
            shown.append(marker)
        done = end
    shown.append(text[done:])
    return "".join(shown)


class HeldSecrets:
    """The values of the credentials MCParr holds, removed from everything it sends back
    (GHSA-g586-q6f4-wwfc). Not their shape: the values themselves, whatever they look like."""

    def __init__(self, values: Iterable[str]) -> None:
        self.values = tuple(v for v in values if v)
        # Longest first, so a value that holds another is replaced whole. A form is matched only
        # as a whole word when it and the value it comes from are both short: a long value
        # cleaned down to a short form is still matched anywhere.
        anywhere: dict[str, bool] = {}
        for v in self.values:
            for f in _forms(v):
                anywhere[f] = anywhere.get(f, False) or len(v) >= _WHOLE_WORD_BELOW
        forms = sorted(anywhere, key=lambda f: (-len(f), f))
        self._forms = tuple(forms)
        self.longest = len(forms[0]) if forms else 0
        # The same forms as they read inside JSON text, for a quick look at a whole answer.
        self._in_json = tuple(
            dict.fromkeys(
                json.dumps(f, ensure_ascii=ascii_only)[1:-1]
                for f in forms
                for ascii_only in (True, False)
            )
        )
        alternatives = [
            re.escape(f)
            if anywhere[f] or len(f) >= _WHOLE_WORD_BELOW
            else rf"(?<![^\W_]){re.escape(f)}(?![^\W_])"
            for f in forms
        ]
        self._pattern = re.compile("|".join(alternatives)) if alternatives else None

    def __bool__(self) -> bool:
        return self._pattern is not None

    def scrub(self, text: str, marker: str = REDACTED) -> str:
        """``text`` with every held value replaced by ``marker``: found in ``text`` as it is, and
        in ``text`` with the characters a fence removes taken out, so such a character inside a
        value, or between two values that overlap, hides no part of either (#167). Every value
        found either way is hidden, with any that overlap it, under one marker."""
        if self._pattern is None:
            return text
        stripped = strip_invisible_map(text)
        spans = self._matches(self._pattern, text) if self._seen_in(text) else []
        if stripped is not None and self._seen_in(stripped[0]):
            plain, at = stripped
            spans += [(at[s], at[e - 1] + 1) for s, e in self._matches(self._pattern, plain)]
        return _masked(text, spans, marker) if spans else text

    def _seen_in(self, text: str) -> bool:
        return any(form in text for form in self._forms)

    @staticmethod
    def _matches(pattern: re.Pattern[str], text: str) -> list[tuple[int, int]]:
        """Where each held value in ``text`` is, overlapping ones included: the search goes on
        one character at a time, not match after match, so a value written over the end of
        another is found too, and :func:`_masked` hides them together."""
        found: list[tuple[int, int]] = []
        at = 0
        while (match := pattern.search(text, at)) is not None:
            found.append(match.span())
            at = match.start() + 1
        return found

    def cut(self, text: str, limit: int, marker: str = REDACTED) -> str:
        """``text`` cut to ``limit`` characters, except that a held value the cut would split is
        replaced whole by the marker: no first part of it is left at the cut."""
        if len(text) <= limit or self._pattern is None:
            return text[:limit]
        window = text[max(0, limit - self.longest + 1) : limit + self.longest]
        if not any(form in window for form in self._forms):
            return text[:limit]
        cut = limit
        while (crossing := self._crossing(self._pattern, text, cut)) is not None:
            cut = crossing  # and again, for a value that overlaps the one that crossed
        return text[:cut] + marker if cut < limit else text[:limit]

    def _crossing(self, pattern: re.Pattern[str], text: str, cut: int) -> int | None:
        """Where the first held value that crosses ``cut`` starts, if one does. Only a value that
        starts less than its length before the cut can cross it. The search goes on one character
        at a time, not match after match, so two values written overlapping are each seen; a
        lookbehind still sees the text before ``at``."""
        at, end = max(0, cut - self.longest + 1), cut + self.longest
        while (match := pattern.search(text, at, end)) is not None and match.start() < cut:
            if match.end() > cut:
                return match.start()
            at = match.start() + 1
        return None

    def trim_start(self, text: str, *, least: int, marker: str = REDACTED) -> str:
        """``text`` with every held value removed, and a first part, ``least`` characters or
        longer, that is the end of a held value: what is left of a value when text was cut, out
        of sight, before it began. Both are found in ``text`` as it is, and hidden together, so
        a value inside another (a user name in a password) hides no part of the outer one."""
        if self._pattern is None:
            return text
        spans = self._matches(self._pattern, text)
        # A cut inside a character of the value leaves its bytes as U+FFFD before the rest.
        rest = text.lstrip(_UNREADABLE)
        if len(rest) >= least:
            head, size = rest[:least], 0
            for form in self._forms:
                at = form.find(head, 1)
                while at != -1:
                    if len(form) - at > size and rest.startswith(form[at:]):
                        size = len(form) - at
                    at = form.find(head, at + 1)
            if size:
                spans.append((0, len(text) - len(rest) + size))
        return _masked(text, spans, marker)

    def trim_end(self, text: str, *, least: int, marker: str = REDACTED) -> str:
        """``text`` with every held value removed, and a last part, ``least`` characters or
        longer, that is the start of a held value: what is left of a value when text was cut,
        out of sight, after it ended. Found and hidden as :meth:`trim_start` does."""
        if self._pattern is None:
            return text
        spans = self._matches(self._pattern, text)
        # A cut inside a character of the value leaves its bytes as U+FFFD after the start.
        rest = text.rstrip(_UNREADABLE)
        if len(rest) >= least:
            tail, size = rest[-least:], 0
            for form in self._forms:
                at = form.find(tail)
                while at != -1:
                    if size < at + least < len(form) and rest.endswith(form[: at + least]):
                        size = at + least
                    at = form.find(tail, at + 1)
            if size:
                spans.append((len(rest) - size, len(text)))
        return _masked(text, spans, marker)

    def appears_in(self, dumped: str) -> bool:
        """Whether a held value may appear in ``dumped``, a JSON text: a quick check before a
        result is cleaned (``service.clean_result``)."""
        return any(form in dumped for form in self._in_json)

    def scrub_json(self, value: object) -> object:
        """``value``, a JSON value, with every string scrubbed, keys included. A tool's result is
        cleaned by its schema instead (``service.clean_result``), which keeps MCParr's own text."""
        if isinstance(value, str):
            return self.scrub(value)
        if isinstance(value, list):
            return [self.scrub_json(v) for v in value]
        if isinstance(value, dict):
            return {
                self.scrub(k) if isinstance(k, str) else k: self.scrub_json(v)
                for k, v in value.items()
            }
        return value


_HELD: ContextVar[HeldSecrets | None] = ContextVar("mcparr_held_secrets", default=None)


@contextmanager
def holding(held: HeldSecrets) -> Iterator[None]:
    """Within this block (a tool call, and the tasks and threads it starts), :func:`redact` also
    removes ``held``'s values."""
    token = _HELD.set(held)
    try:
        yield
    finally:
        _HELD.reset(token)


# The values the running configuration holds, for text this process writes outside a tool call:
# its own log (#134). The service sets it at start and on every reload.
_PROCESS_HELD: HeldSecrets | None = None


def hold_for_process(held: HeldSecrets) -> None:
    """Make ``held`` the values :func:`redact_for_log` removes outside a tool call."""
    global _PROCESS_HELD
    _PROCESS_HELD = held


@contextmanager
def holding_also(values: Iterable[str]) -> Iterator[None]:
    """Within this block, ``values`` are held as well as the process's own (#134): credentials
    typed into the interface's Test, sent before they are saved and so before they are held."""
    base = _PROCESS_HELD.values if _PROCESS_HELD is not None else ()
    with holding(HeldSecrets([*base, *values])):
        yield


def redact_for_log(text: str) -> str:
    """:func:`redact` for a line of MCParr's own log: held values are removed in or out of a tool
    call, so one that reaches a log line through an error's text is not written down (#134)."""
    if _HELD.get() is None and _PROCESS_HELD is not None:
        with holding(_PROCESS_HELD):
            return redact(text)
    return redact(text)


def held_margin() -> int:
    """During a tool call, the length of the longest form of a held value; otherwise 0. Text
    read this far past a cut holds any value the cut would split."""
    held = _HELD.get()
    return held.longest if held is not None else 0


def cut_held(text: str, limit: int) -> str:
    """``text[:limit]``, for service text cut before it is redacted: during a tool call, a held
    value the cut would split is replaced whole (see :meth:`HeldSecrets.cut`)."""
    held = _HELD.get()
    return held.cut(text, limit, HELD_MARK) if held is not None else text[:limit]


def scrub_held(text: str) -> str:
    """During a tool call, ``text`` with every held value replaced by the marker: for service
    text that is rewritten (paths shortened, characters removed) before :func:`redact` sees it,
    so no rewrite can break up a value first."""
    held = _HELD.get()
    return held.scrub(text, HELD_MARK) if held is not None else text


def trim_held(text: str, *, start: bool = False, end: bool = False, least: int = 1) -> str:
    """During a tool call, ``text`` without a part of a held value, ``least`` characters or
    longer, at an edge where someone else cut it (see :meth:`HeldSecrets.trim_start`)."""
    held = _HELD.get()
    if held is None:
        return text
    text = held.trim_start(text, least=least, marker=HELD_MARK) if start else text
    return held.trim_end(text, least=least, marker=HELD_MARK) if end else text


def _clear_of_marks(text: str, limit: int) -> str:
    """``text[:limit]``, but a held value's mark the cut would split is kept whole."""
    start = text.find(HELD_MARK, max(0, limit - len(HELD_MARK) + 1), limit + len(HELD_MARK))
    if start == -1 or start >= limit:
        return text[:limit]
    return text[: start + len(HELD_MARK)]


def redact(text: str, *, max_length: int = DEFAULT_MAX_LENGTH, keep_marks: bool = False) -> str:
    """Return ``text`` with every secret-shaped value, and every held one, replaced by a marker.
    With ``keep_marks``, a held value keeps its mark (see HELD_MARK), for a kind's own pattern to
    read after this; the text must then pass :func:`redact` again, which turns it into the
    marker."""
    # Held values first, found as written and as a fence would show them (see HeldSecrets.scrub),
    # then the text as a fence would show it, so a character the fence drops hides no secret's
    # shape either (#167). Line breaks stay, so a log record keeps its lines; text bound for a
    # fence comes here as the one line the fence makes of it (kinds.common.text).
    held = _HELD.get()
    if held is not None:
        text = held.scrub(text, HELD_MARK)
    text = strip_invisible(text)
    if len(text) > max_length:
        text = _clear_of_marks(text, max_length) + TRUNCATED
    text = _HEADER_KEYED.sub(rf"\1{REDACTED}", text)
    text = _HEADER_PLAIN.sub(rf"\1 {REDACTED}", text)
    text = _URL_USERINFO.sub(rf"\1{REDACTED}@", text)
    text = _tracker_urls(_TRACKER_URL, text)
    text = _tracker_urls(_TRACKER_URL_ENCODED, text)
    text = _JWT.sub(REDACTED, text)
    text = _SECRET_KEYED.sub(_secret, text)
    text = _SECRET_PARAM.sub(_secret, text)
    text = _BEARER.sub(rf"\1{REDACTED}", text)
    text = _EMAIL.sub(REDACTED_EMAIL, text)
    text = _IPV6.sub(_ipv6, text)
    text = _IPV4.sub(_ipv4, text)
    text = _LONG_HEX.sub(REDACTED, text)
    text = _TOKEN_LIKE.sub(_token_like, text)
    if keep_marks:
        return text
    # Every held value's mark, here or from a kind's own step before (see HELD_MARK), and only now.
    text = text.replace(HELD_MARK, REDACTED)
    return _AFTER_MARKER.sub(rf"\1{REDACTED}", text)
