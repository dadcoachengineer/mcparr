"""autobrr (PRD sections 4 and 5): IRC health, filters, and what happened to each release.

Every request reads autobrr's database or its in-memory IRC state, through its API
(``internal/http``, branch ``develop``, commit 3ee8a2f, read 2026-12-16) with an ``X-API-Token``
header (``internal/http/middleware.go``). Since v1.91.0 an API key can be limited to read access
per resource; these requests need ``read`` on config, irc, filters and releases:

- ``GET /api/config``: the version (and settings, which are not returned);
- ``GET /api/irc``: each network's and channel's connection state (``GetNetworksWithHealth``);
- ``GET /api/filters`` and ``GET /api/filters/{id}``: the filters, and one filter's match fields
  and actions;
- ``GET /api/release``: releases, newest first, with each filter and push outcome.

This is why PRD rule R1 exists: no filter test (``POST /api/filters/external/test``), no indexer or
download client test, no IRC command, restart or announce, and no release retry is on the list.
Never returned: an IRC network's server, port, password, nick, NickServ account, invite command,
bouncer or proxy; a filter's external filters (an exec command, a webhook's data and headers) and
notifications; an action's download client and settings; a release's ``download_url`` and
``info_url`` (each can hold a passkey) and torrent ids.

A connection error's text, which autobrr builds from a network's fields, has each of their values
removed: an invite command also word by word, and a value under four characters only as a word or
with digits after it (an alternative nick such as ``bob2``; a value of digits alone only as a word,
so a port's digits stay). An e-mail address at such a value, or
at a host under it, is masked whole, and anything shaped like a host name is masked, though not its
port number.
"""

from __future__ import annotations

import functools
import itertools
import math
import re
import string
from bisect import bisect_right
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from enum import StrEnum
from typing import Any, Final
from urllib.parse import unquote

import anyio
from pydantic import Field

from mcparr.config import KindSchema
from mcparr.kinds.base import Probe, ServiceKind, clean_version
from mcparr.kinds.common import (
    MESSAGE_LENGTH,
    Paged,
    PagedInput,
    as_dict,
    as_list,
    choose_instance,
    flag,
    get_json,
    message,
    number,
    read,
    text,
    when,
    whole,
    word,
)
from mcparr.kinds.servarr import NoOptions
from mcparr.outbound.client import ServiceClient
from mcparr.outbound.rules import RequestList, RequestRule
from mcparr.safety.fence import FENCE_CLOSE, TRUNCATION_MARKER, clean_text, fence, one_line
from mcparr.safety.redact import (
    HELD_MARK,
    JWT_SHAPE,
    REDACTED,
    REDACTED_EMAIL,
    REDACTED_HOST,
    REDACTED_IP,
    REDACTED_URL,
    held_bounded,
    held_forms_in,
    held_values,
    holds_held,
    mark_room,
    marked,
    note_held,
    redact,
    redact_as_before,
    scrub_held,
    shows_more,
    shows_other,
    value_forms,
)
from mcparr.tools.registry import ToolContext, ToolItem, ToolSpec

KIND: Final = "autobrr"
MAX_ERRORS: Final = 5
# A DNS name: two or more labels, the last one letters (a TLS error can name a certificate's host).
_HOST: Final = re.compile(
    # A label of 1 to 63 characters that neither starts nor ends with "-".
    rf"(?<![A-Za-z0-9.-])(?:(?!-){mark_room('A-Za-z0-9-', 1, 63)}(?<!-)\.)+"
    r"[A-Za-z]{2,63}"
    r"(?![A-Za-z0-9-])"
)
# The same, on text that held a held value's mark (#212): also right after a marker and a ".",
# where the redactor masked a run the mark let it read whole, and with a last label that ends at a
# mark, which would otherwise be read with the mark's letters as one label too long.
_HOST_LABEL: Final = rf"(?!-){mark_room('A-Za-z0-9-', 1, 63)}(?<!-)\."
_HOST_MARKED: Final = re.compile(
    rf"(?:(?<![A-Za-z0-9.-])|(?<={re.escape(REDACTED)}\.))"
    rf"(?:(?:{_HOST_LABEL})+"
    rf"(?:[A-Za-z]{{2,63}}(?![A-Za-z0-9-])|[A-Za-z]{{2,63}}?(?={HELD_MARK}))"
    # Or two labels or more up to a marker, which masked a last label the mark let a pass read
    # with the run after it.
    rf"|(?:{_HOST_LABEL}){{2,}}(?={re.escape(REDACTED[:-1])}))"
)
# The fields of an IRC network (``domain.IrcNetworkWithHealth``) that identify it or its account.
_NETWORK_SECRETS: Final = (
    "server", "pass", "nick", "current_nick", "preferred_nick", "invite_command", "bouncer_addr",
)  # fmt: skip
_NESTED_SECRETS: Final = {
    "auth": ("account", "password"),
    "proxy": ("name", "addr", "user", "pass"),
}
# An invite command (``PRIVMSG Bot !invite user key``) is also split into its words, because a
# rejection names the bot and can echo the key (internal/irc/handler.go). These words are IRC
# verbs, not secrets, and are left in the text.
_INVITE_SPLIT: Final = re.compile(r"[\s;,]+")
_IRC_VERBS: Final = frozenset({"privmsg", "notice", "msg", "/msg", "invite", "!invite"})
# Digits that may follow a short value that is a nick, as in an alternative nick (``bob2``): the
# value is found before them, and they stay. A ``_`` or other mark after it (``bob_0``, irc-go's
# retry of a taken nick) already ends a word. Not for a value of digits alone, which would then be
# found at the start of a port number. Digits only: a match starts after a character that is no
# letter or digit, so no run is read again from a second start, whatever the value (#43).
_NICK_SUFFIX: Final = r"[0-9]*+"
# The local part of an e-mail address at a secret, or at a host under it: masked with it, as the
# redactor would have masked the whole address. The run starts at a boundary, so a long run of
# such characters is read once, not from each of its characters (#43).
# The secret may start partway into a label ("ops@xirc..."): the labels and the part of one
# before it are masked too, up to the mark. The "@" may be percent-encoded ("%40"), which a second
# pass reads, after the first has masked any address with a plain "@" (#212).
_NOT_MARK: Final = rf"(?!{HELD_MARK})"
_AT_SECRET: Final = (
    rf"(?:(?:{_NOT_MARK}[A-Za-z0-9-])++\.)*+(?:{_NOT_MARK}[A-Za-z0-9-])*+"
    # Or an address the redactor masked whole, which the value ran into ("ops@MARK-a@example.org").
    rf"(?={re.escape(REDACTED)}|{re.escape(REDACTED_EMAIL)}|{HELD_MARK})"
)
# A local part may also start right after a mark, which is an edge as the marker it becomes is
# ("xMARK0b37-u_1@MARK"); from there it does not run past the next mark, so each run is still
# read once.
_LOCAL_PART: Final = re.compile(
    rf"(?:(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]++"
    rf"|(?<={HELD_MARK})(?:{_NOT_MARK}[A-Za-z0-9._%+-])++)@{_AT_SECRET}"
)
_LOCAL_PART_ENCODED: Final = re.compile(
    rf"(?:(?<![A-Za-z0-9._%+-])(?:(?!%40)[A-Za-z0-9._%+-])++"
    rf"|(?<={HELD_MARK})(?:(?!%40){_NOT_MARK}[A-Za-z0-9._%+-])++)%40{_AT_SECRET}"
)
# A token right after a value taken out, which the redactor would not find once the marker is a
# mark: masked with the value, as it was beside the marker (#212).
_TOKEN_AFTER_VALUE: Final = re.compile(rf"(?<={re.escape(REDACTED)}){JWT_SHAPE}")
# f2c9936's local part, for the output that version gives (see _error).
_LOCAL_PART_AS_BEFORE: Final = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]++@(?:[A-Za-z0-9-]++\.)*+"
    rf"(?={re.escape(REDACTED)}|{HELD_MARK})"
)
# The local part and any labels before the secret are masked; the "@" and the marker stay, so
# message() redacts a value after it ("[REDACTED] = ...") again.
_LOCAL_PART_MASK: Final = REDACTED + "@"
# A percent-encoded "@" is masked with the local part, not written as "@", so a URL's user
# information still ends where it did, and no "%40" is left to show as a word of its own.
_LOCAL_PART_ENCODED_MASK: Final = REDACTED

SCHEMA: Final = KindSchema(
    name=KIND,
    credential_parts=frozenset({"api_key"}),
    required_parts=frozenset({"api_key"}),
    options=NoOptions,
)

REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        RequestRule("config", "GET", "/api/config"),
        RequestRule("irc", "GET", "/api/irc"),
        RequestRule("filters", "GET", "/api/filters"),
        RequestRule("filter", "GET", "/api/filters/{id:int}"),
        RequestRule(
            "releases",
            "GET",
            "/api/release",
            fixed_query={"offset": "0"},
            free_query=frozenset({"limit", "push_status"}),
        ),
    ),
)


def headers(credentials: Mapping[str, str]) -> Mapping[str, str]:
    return {"X-API-Token": credentials["api_key"]}


async def probe(client: ServiceClient) -> Probe:
    config = as_dict(await get_json(client, "config"), KIND, client.instance)
    return Probe(version=clean_version(config.get("version")))


def _time(value: object) -> str | None:
    """A Go ``time.Time``; its zero value (year 1) means never."""
    moment = when(value)
    return None if moment is None or moment.startswith("0001-") else moment


def _secrets(network: Mapping[str, Any]) -> list[str]:
    """The values of a network's identifying fields, longest first."""
    found = [network.get(key) for key in _NETWORK_SECRETS]
    for key, names in _NESTED_SECRETS.items():
        nested = network.get(key)
        if isinstance(nested, dict):
            found.extend(nested.get(name) for name in names)
    invite = network.get("invite_command")
    if isinstance(invite, str):
        found.extend(w for w in _INVITE_SPLIT.split(invite) if w.casefold() not in _IRC_VERBS)
    cleaned = (clean_text(v) for v in found if isinstance(v, str))
    return sorted({v for v in cleaned if v.strip()}, key=len, reverse=True)


def _scrub(value: str, secrets: Iterable[str]) -> tuple[str, bool]:
    # Each secret is found with the bracketed marker as the edge of every value removed before it
    # (a mark's letters would join a short value or a held one to its neighbour), and the held
    # values are found again with those edges. Only then does every marker become the held values'
    # letters-only mark, so the redactor reads the run around it whole (a token, a "Bearer" value)
    # and masks it all (#212); redact() turns the mark into the marker last. The secrets are found
    # all at once, not one after another (see _masked_at_once); whether that gives other text than
    # taking them out one after another in the order given would is returned with it (#311).
    text = value.replace(HELD_MARK, REDACTED)
    forms = list(dict.fromkeys(secret.replace(HELD_MARK, REDACTED) for secret in secrets))
    if _apart(text, forms):
        # Then taking them out one after another gives the same text in any order, the one found
        # at once, so they are, which is quicker.
        return _finished(_one_by_one(text, forms)), False
    masked = _Masked(text, forms)
    if masked.whole:
        return HELD_MARK, True
    scrubbed = _finished(masked.text_masked())
    return scrubbed, scrubbed != _finished(_one_by_one(text, forms), note=False)


def _one_by_one(text: str, forms: Iterable[str]) -> str:
    # Each secret taken out of the text the ones before it left, in the order given.
    for form in forms:
        text = _secret_pattern(form).sub(REDACTED, text)
    return text


def _finished(text: str, *, note: bool = True) -> str:
    # The held values found again with the secrets' markers as edges, and a token right after a
    # marker masked with it; then each marker becomes the held values' mark (see _scrub).
    scrubbed = _TOKEN_AFTER_VALUE.sub(REDACTED, scrub_held(text, note=note))
    return scrubbed.replace(REDACTED, HELD_MARK)


def _may_be_found(secrets: Iterable[str], *texts: str) -> list[str]:
    """Those of ``secrets`` that a step taking them out of one of ``texts`` may find, whatever
    was taken out before: where one is in the text, in any case, or across a marker (it has a
    bracket, as "[" and "]" start and end one), or in one, or where a held value's mark in it is
    a marker. One that may not masks nothing wherever it is taken out (#311)."""
    # Of ASCII text alone, a pattern that ignores case reads past nothing but the case of a
    # letter, which lower case reads past as quickly as a search for the text as written.
    lowered = [text.lower() for text in texts] if all(t.isascii() for t in texts) else None

    def may_be_found(secret: str) -> bool:
        if HELD_MARK in secret or "[" in secret or "]" in secret:
            return True
        if _secret_pattern(secret).search(REDACTED * 2):
            return True
        if lowered is not None and secret.isascii():
            return any(secret.lower() in text for text in lowered)
        return any(re.search(re.escape(secret), text, re.IGNORECASE) for text in texts)

    return [secret for secret in secrets if may_be_found(secret)]


def _apart(text: str, forms: Sequence[str]) -> bool:
    """Whether no secret in ``forms`` can touch another in ``text``: none overlaps another or
    itself, none shorter than 4 characters has an edge that is not a word's, none has a bracket
    or is found in a marker, and no held value nor token is there for one to cut (#311)."""
    if "eyJ" in text or held_forms_in(text):
        return False
    if any("[" in value or "]" in value for value in held_values()):
        return False
    together = _together(tuple(forms))
    if together is None:
        return True
    # Each place is read with every pair of them, which past _APART_READ costs more than
    # finding them at once.
    return len(together.pattern) * len(text) <= _APART_READ and together.search(text) is None


_APART_READ: Final = 100_000_000
_TOGETHER: Final = 64


@functools.lru_cache(maxsize=64)
def _together(forms: tuple[str, ...]) -> re.Pattern[str] | None:
    """What ``text`` holds where two of ``forms`` may touch (see _apart): one with the other
    inside it, the two overlapping, or one right before a short one, or a short one before
    another with only a nick's digits between (where the short one may wait for the other);
    ``.`` (any character) if one has a bracket or is found in a marker, or past _TOGETHER of
    them, whose pairs grow as the square of their number: then they are found at once."""
    if len(forms) > _TOGETHER:
        return re.compile(".", re.DOTALL)
    if any("[" in f or "]" in f or _secret_pattern(f).search(REDACTED * 2) for f in forms):
        return re.compile(".", re.DOTALL)
    # Each secret, and each end of one, read once, not for every pair.
    whole = {form: re.compile(re.escape(form), re.IGNORECASE) for form in forms}
    ends = {
        form: [
            re.compile(re.escape(form[len(form) - size :]), re.IGNORECASE)
            for size in range(len(form))
        ]
        for form in forms
    }
    found: list[str] = []
    for first in forms:
        for second in forms:
            if first is not second and whole[second].search(first):
                found.append(re.escape(first))
            for size in range(1, min(len(first), len(second))):
                if ends[first][size].fullmatch(second[:size]):
                    found.append(re.escape(first) + re.escape(second[size:]))
            if len(second) < 4 and _ALNUM.match(first[-1]):
                found.append(re.escape(first) + re.escape(second))
            if len(first) < 4 and first.isdigit() and _ALNUM.match(second[0]):
                found.append(re.escape(first) + re.escape(second))
            elif len(first) < 4 and _LETTER_AFTER_DIGITS.match(second + "x"):
                # A nick waits on what is after its digits only where that is a letter: the
                # value after it is one, or digits then one, or digits alone and then the text.
                found.append(re.escape(first) + "[0-9]*" + re.escape(second))
    return re.compile("|".join(found), re.IGNORECASE) if found else None


def _overlaps_itself(secret: str) -> bool:
    # Whether ``secret`` starts with what it ends with, in any case, so two of it may overlap.
    return any(_same(secret[-size:], secret[:size]) for size in range(1, len(secret)))


def _same(part: str, other: str, *, inside: bool = False) -> bool:
    # Whether ``part`` is ``other`` ignoring case, as a secret is found, or with ``inside`` in it.
    pattern = re.compile(re.escape(part), re.IGNORECASE)
    return (pattern.search if inside else pattern.fullmatch)(other) is not None


def _secret_pattern(secret: str) -> re.Pattern[str]:
    # A network secret in any case; one shorter than 4 characters only as a word (a nick with
    # IRC's suffixes after it).
    pattern = re.escape(secret)
    if len(secret) < 4:
        suffix = "" if secret.isdigit() else _NICK_SUFFIX
        pattern = rf"(?<![A-Za-z0-9]){pattern}(?={suffix}(?![A-Za-z0-9]))"
    return re.compile(pattern, re.IGNORECASE)


_ALNUM: Final = re.compile(r"[A-Za-z0-9]", re.IGNORECASE)
_DIGITS: Final = re.compile(r"[0-9]*")
_LETTER_AFTER_DIGITS: Final = re.compile(r"[0-9]*+[A-Za-z]", re.IGNORECASE)
_TOKEN: Final = re.compile(JWT_SHAPE)
_MASKED: Final = re.compile(rb"[^\x00]+")


def _masked_at_once(text: str, forms: Sequence[str]) -> str:
    """``text`` with every place a secret in ``forms`` is found masked at once, in one marker
    for each run of them that overlap, whatever their order (#311).

    Taken out one after another, each secret was found in the text the ones before it left, so
    which part of two that overlap showed, and whether a short one beside another was a word,
    depended on their order, which for secrets of the same length came from a set. Here each is
    found in the text as it is (with the held values' marks, which are there before any secret is
    taken out), every place it starts, overlapping ones included. A secret shorter than 4
    characters is masked where its edges are a word's (see _secret_pattern), or where an edge
    that is not is a place already masked, as a marker there would be: grown so, place by place,
    to the least set that holds every secret found and is closed under that rule. Then the held
    values and a token right after a marker that a masked place cuts are masked with it (the
    steps after the secrets would find them whole), and so is a piece of a secret written across
    a marker (one with a bracket) beside a masked place. No marker is written until the end, so
    no secret is found in one.

    So every character any order of taking the secrets out one after another masks is masked
    here too. By induction on the steps of such an order: each place masked before a step is in
    this set; a step masks a match of one secret in the text so far. If the match is all
    characters of the text as it is, it is a place that secret is found here, and an edge that is
    a marker there is a masked place here, so it is in the set. If it holds a character of a
    marker, it holds a bracket (a run of markers starts with "[" and ends with "]", however later
    steps cut it), so the secret has one, and what it masks beside the marker is a piece masked
    here. The held values and the token after a marker, found after the secrets, follow the same
    way. Where no secrets overlap, no edge waits on another and none has a bracket, this is the
    text taking them out one after another gives, in any order."""
    return _Masked(text, forms).text_masked()


_PIECES: Final = 32
_PIECES_READ: Final = 50_000_000
_PIECES_FOUND: Final = 1_000_000
_PIECES_LEFT: Final = 100_000
_WAITS: Final = 100_000


def _pieces(forms: Iterable[str], text: str) -> list[tuple[bool, str]] | None:
    """The pieces of ``forms`` that may be found beside a marker and are in ``text``, in any
    case, each once; None past _PIECES of them, or past _PIECES_READ characters made or read to
    find them. A secret with a bracket may be found across a marker, as "[" and "]" start and end
    it: what of it is before a "[" a marker may start at (one followed by "R", or a later
    marker's "[", or nothing), up to it from the start or a "]", is masked where it ends at a
    masked place (True), and what is after such a "]" where it starts after one (False). A piece
    not in the text masks nothing, so it is not looked for again (#311)."""
    found: dict[tuple[bool, str], None] = {}
    read: dict[tuple[bool, str], None] = {}
    lowered = text.lower() if text.isascii() else None  # as in _may_be_found
    cost = 0
    for piece in _all_pieces(forms):
        cost += len(piece[1])
        if piece not in read:
            read[piece] = None
            cost += len(text)
            if lowered is not None and piece[1].isascii():
                if piece[1].lower() in lowered:
                    found[piece] = None
            elif re.search(re.escape(piece[1]), text, re.IGNORECASE) is not None:
                found[piece] = None
        if cost > _PIECES_READ or len(found) > _PIECES:
            return None
    return list(found)


def _all_pieces(forms: Iterable[str]) -> Iterator[tuple[bool, str]]:
    # Each piece of ``forms`` (see _pieces), as often as a form holds it.
    for form in forms:
        for at, char in enumerate(form):
            if char == "[" and at > 0 and (at + 1 == len(form) or form[at + 1] in "Rr["):
                for start in {0, *(k + 1 for k in range(at) if form[k] == "]")} - {at}:
                    yield True, form[start:at]
            if char == "]" and at + 1 < len(form) and (at == 0 or form[at - 1] in "Dd]"):
                stops = {len(form), *(k for k in range(at + 1, len(form)) if form[k] == "[")}
                for stop in stops - {at + 1}:
                    yield False, form[at + 1 : stop]


class _Masked:
    """The places of a text masked, grown to a fixed point (see _masked_at_once): each place is
    masked once, and a short secret whose edge is not a word's waits for the place beside it.
    ``whole`` is whether the secrets, and the values held, have more pieces in the text than
    _PIECES (see _pieces), or those are found more than _PIECES_FOUND times, or more than
    _PIECES_LEFT where not all is masked already, or more than _WAITS short secrets wait: then
    the whole text is masked, not looked for."""

    def __init__(self, text: str, forms: Sequence[str]) -> None:
        self.text = text
        size = len(text)
        # 1 where masked; ``joined`` 1 where a secret found runs over the place before and this
        # one, so a run of them is one marker and two side by side are two, as before.
        self.places = bytearray(size)
        self.joined = bytearray(size + 1)
        self.marks = [match.span() for match in re.finditer(re.escape(REDACTED), text)]
        self.mark_starts = [start for start, _ in self.marks]
        # Only while a secret waits is each place masked kept, to be read in turn.
        self.watching = False
        self.new: list[int] = []
        self.waiting: list[list[int]] = []  # start, end, start is an edge, end is an edge
        self.after: dict[int, list[int]] = {}  # by the place before the secret
        self.before: dict[int, list[int]] = {}  # by the place after it (a value of digits)
        self.before_digits: dict[int, list[int]] = {}  # by its end, for a nick's digits
        self.reached = bytearray(size + 1)
        self.wanted = bytearray(size + 1)  # 1 at a place a secret waits for
        self.beside_end: dict[int, list[tuple[int, int]]] = {}
        self.beside_start: dict[int, list[tuple[int, int]]] = {}
        bracketed = (v for v in held_values() if "[" in v or "]" in v)
        # Those of the secrets, and of the values held, which the step after the secrets finds.
        pieces = _pieces([*forms, *(f for v in bracketed for f in value_forms(v))], text)
        self.whole = pieces is None
        if pieces is None:
            return
        self.find(forms, pieces)
        if self.whole:
            return
        self.settle()
        self.cut_ones()

    def find(self, forms: Sequence[str], pieces: Sequence[tuple[bool, str]]) -> None:
        # Each secret at every place it starts, where its edges are a word's. One that may
        # overlap itself (its start is its end) is looked for at every place, with the others
        # that may, the longest at each place: one shorter there masks no place it does not.
        # One that may not is found where the one before it ends, as quickly as the steps
        # before. Then each shorter than 4 characters whose edge is not a word's waits for a
        # place, and each piece for the place beside it: not one all of whose places are masked
        # already, which masks no more.
        text = self.text
        longest = sorted({form for form in forms if form}, key=len, reverse=True)
        if not longest:
            return
        itself = [form for form in longest if _overlaps_itself(form)]
        if itself:
            words = "|".join(_secret_pattern(form).pattern for form in itself)
            found = re.finditer(f"(?=({words}))", text, re.IGNORECASE)
            self.add_spans((match.start(), match.end(1)) for match in found)
        for form in longest:
            if form not in itself:
                self.add_spans(match.span() for match in _secret_pattern(form).finditer(text))
        groups: dict[tuple[int, bool], list[str]] = {}
        for form in longest:
            if len(form) < 4:
                groups.setdefault((len(form), form.isdigit()), []).append(form)
        for (length, digits), group in groups.items():
            literal = "|".join(re.escape(form) for form in group)
            # Not a word's edge: a letter or digit before it, or one after it (after a nick's
            # digits, a letter).
            after = r"[A-Za-z0-9]" if digits else r"[0-9]*+[A-Za-z]"
            waits = rf"(?=(?<=[A-Za-z0-9])(?:{literal})|(?:{literal})(?={after}))"
            for match in re.finditer(waits, text, re.IGNORECASE):
                start = match.start()
                if self.places.find(0, start, start + length) == -1:
                    continue
                if len(self.waiting) == _WAITS:
                    self.whole = True
                    return
                self._wait(start, start + length, digits=digits)
        places = self.places
        seen, left = _PIECES_FOUND, _PIECES_LEFT
        for at_end, piece in pieces:
            for match in re.finditer(f"(?=({re.escape(piece)}))", text, re.IGNORECASE):
                seen -= 1
                start, end = match.span(1)
                if places.find(0, start, end) != -1:
                    left -= 1
                elif seen >= 0:
                    continue
                if seen < 0 or left < 0:
                    self.whole = True
                    return
                if at_end:
                    self.beside_end.setdefault(end, []).append((start, end))
                else:
                    self.beside_start.setdefault(start - 1, []).append((start, end))
        self._want()
        wanted = self.wanted
        at = wanted.find(1)
        while at != -1:
            if self.places[at]:
                self.new.append(at)
            at = wanted.find(1, at + 1)

    def _want(self) -> None:
        # The places the secrets wait for: the one before, the one after, the digits after a
        # nick and the place after them (each run of them marked once), and a piece's neighbor.
        wanted = self.wanted
        for waits in (self.after, self.before, self.beside_end, self.beside_start):
            for at in waits:
                if 0 <= at < len(self.text):
                    wanted[at] = 1
        for end in sorted(self.before_digits, reverse=True):
            stop = self._digits_end(end)
            at = end
            while at <= stop and not self.reached[at]:
                wanted[at] = self.reached[at] = 1
                at += 1
        self.reached[:] = bytes(len(self.reached))
        self.watching = wanted.find(1) != -1

    def _wait(self, start: int, end: int, *, digits: bool) -> None:
        text = self.text
        first = start == 0 or _ALNUM.match(text, start - 1) is None
        after = end if digits else self._digits_end(end)
        last = after == len(text) or _ALNUM.match(text, after) is None
        at = len(self.waiting)
        self.waiting.append([start, end, int(first), int(last)])
        if not first:
            self.after.setdefault(start - 1, []).append(at)
        if not last:
            (self.before if digits else self.before_digits).setdefault(end, []).append(at)

    def _digits_end(self, at: int) -> int:
        # Where the run of digits from ``at`` ends.
        digits = _DIGITS.match(self.text, at)
        return at if digits is None else digits.end()

    def add_spans(self, spans: Iterable[tuple[int, int]]) -> None:
        """Mask each of ``spans``, by start: in runs, each set at once."""
        runs: list[tuple[int, int]] = []
        run_start = run_end = joined_start = joined_end = -1
        for start, end in spans:
            if start > run_end:
                if run_end > run_start:
                    runs.append((run_start, run_end))
                run_start = start
            if end > run_end:
                run_end = end
            if start >= joined_end:
                if joined_end - joined_start > 1:
                    self._join(joined_start, joined_end)
                joined_start = start
            if end > joined_end:
                joined_end = end
        if run_end > run_start:
            runs.append((run_start, run_end))
        if joined_end - joined_start > 1:
            self._join(joined_start, joined_end)
        places = self.places
        for start, end in runs:
            if self.marks or (self.watching and self.wanted.find(1, start, end) != -1):
                self.add(start, end, join=False)
            else:
                places[start:end] = b"\x01" * (end - start)

    def _join(self, start: int, end: int) -> None:
        self.joined[start + 1 : end] = b"\x01" * (end - start - 1)

    def add(self, start: int, end: int, *, join: bool = True) -> None:
        """Mask ``start`` to ``end``, with any held value's mark it overlaps (a short secret may
        be in one), so no marker is written inside a mark."""
        index = bisect_right(self.mark_starts, end - 1) - 1
        while index >= 0 and self.marks[index][1] > start:
            mark_start, mark_end = self.marks[index]
            if mark_start < start or mark_end > end:
                start, end = min(start, mark_start), max(end, mark_end)
                join = True
            index -= 1
        if join and end - start > 1:
            self._join(start, end)
        places = self.places
        if self.watching:
            at = self.wanted.find(1, start, end)
            while at != -1:
                if not places[at]:
                    self.new.append(at)
                at = self.wanted.find(1, at + 1, end)
        places[start:end] = b"\x01" * (end - start)

    def settle(self) -> None:
        """Mask each secret that waits for a place, once that place is masked, until none is."""
        text = self.text
        while self.new:
            at = self.new.pop()
            for waits in self.after.pop(at, ()):
                self._edge(waits, 2)
            for waits in self.before.pop(at, ()):
                self._edge(waits, 3)
            # A nick's end waits for a place masked at its end or in the digits after it.
            end = at
            while not self.reached[end]:
                self.reached[end] = 1
                for waits in self.before_digits.pop(end, ()):
                    self._edge(waits, 3)
                if end == 0 or text[end - 1] not in string.digits:
                    break
                end -= 1
            for span in [*self.beside_end.pop(at, ()), *self.beside_start.pop(at, ())]:
                self.add(*span)

    def _edge(self, waits: int, edge: int) -> None:
        # Each edge is waited on at one place, read once, so a secret is masked once.
        secret = self.waiting[waits]
        secret[edge] = 1
        if secret[2] and secret[3]:
            self.add(secret[0], secret[1])

    def cut_ones(self) -> None:
        """Mask a held value or a token after a marker that a masked place cuts: the steps after
        the secrets find it whole where it was not cut, and here a part of it would show."""
        text = self.text
        places = self.places
        if places.find(1) == -1:
            return
        cut: list[tuple[list[int], int]] = []
        for form, anywhere in held_forms_in(text).items():
            starts: list[int] = []
            for start in _starts(text, re.escape(form), ignore_case=False):
                end = start + len(form)
                if places.find(1, start, end) == -1:
                    continue
                if anywhere or (
                    (start == 0 or not text[start - 1].isalnum() or places[start - 1])
                    and (end == len(text) or not text[end].isalnum() or places[end])
                ):
                    starts.append(start)
            if starts:
                cut.append((starts, len(form)))
                note_held(form)
        # The token step comes after the held values', so a held value's mask is a marker too.
        for starts, length in cut:
            self.add_spans([(start, start + length) for start in starts])
        tokens: list[tuple[int, int]] = []
        at = text.find("eyJ")
        while at != -1:
            if at and (places[at - 1] or text.endswith(REDACTED, 0, at)):
                token = _TOKEN.match(text, at)
                if token is not None and places.find(1, at, token.end()) != -1:
                    tokens.append(token.span())
            at = text.find("eyJ", at + 1)
        for start, end in tokens:
            self.add(start, end)

    def text_masked(self) -> str:
        """The text with each run of masked places that overlap one marker: a run of places
        masked is as many markers as runs of secrets that overlap in it."""
        text = self.text
        pieces: list[str] = []
        shown = 0
        for run in _MASKED.finditer(self.places):
            start, end = run.span()
            pieces += [text[shown:start], REDACTED * (1 + self.joined.count(0, start + 1, end))]
            shown = end
        return "".join(pieces) + text[shown:]


def _starts(text: str, pattern: str, *, ignore_case: bool = True) -> list[int]:
    """Every place ``pattern`` matches in ``text``, overlapping ones too."""
    flags = re.IGNORECASE if ignore_case else 0
    return [match.start() for match in re.finditer(f"(?=(?:{pattern}))", text, flags)]


def _scrub_as_before(value: str, secrets: Iterable[str]) -> str:
    # _scrub as it was at f2c9936, for the output that version gives (see _error).
    for secret in secrets:
        pattern = re.escape(secret)
        if len(secret) < 4:
            suffix = "" if secret.isdigit() else _NICK_SUFFIX
            pattern = rf"(?<![A-Za-z0-9]){pattern}(?={suffix}(?![A-Za-z0-9]))"
        value = re.sub(pattern, REDACTED, value, flags=re.IGNORECASE)
    return value


def _held_beside_marks(value: str) -> str:
    # A short held value is found only as a whole word, and a mark's letters join it to the value
    # removed before it, where the marker it becomes would not: so it is looked for again between
    # the marks, once the redactor has masked what followed it (#212).
    if not holds_held(value):
        return value
    return HELD_MARK.join(scrub_held(part) for part in value.split(HELD_MARK))


def _errors(field: str, value: object, secrets: Iterable[str] = ()) -> list[str]:
    texts = (v for v in (value if isinstance(value, list) else []) if isinstance(v, str))
    found = (_error(field, v, list(secrets)) for v in texts)
    # Only as many as are returned are read, so a user name is noted only from those (#300).
    return list(itertools.islice((error for error in found if error is not None), MAX_ERRORS))


def _error(field: str, value: str, secrets: list[str]) -> str | None:
    # f2c9936 held fewer forms of a value, and a mark where one held since stands can keep a
    # network value glued to it from being found: the error the same steps give with those forms
    # alone, the secrets read as they mark them included, which shows no more than f2c9936's did,
    # bounds this one too. It is never given itself, as it shows the form; the whole error is
    # masked instead (#134).
    # Both errors, this one and its bound, read the tie orders within one budget (#311).
    masked: str | None = fence(KIND, field, REDACTED, max_length=MESSAGE_LENGTH)
    budget = _TieBudget()
    return held_bounded(
        lambda: _error_marked(field, value, secrets, budget),
        masked,
        shows=lambda error, bound: _shows_other(
            error, bound, field, _with_forms([*held_values(), *secrets])
        ),
    )


def _error_marked(field: str, value: str, secrets: list[str], budget: _TieBudget) -> str | None:
    # Each secret also as it reads once a held value in it is marked, so it is still found whole;
    # not one that is only marks, which the held values already cover and a host name may hold.
    # A secret read, not returned: a user name found in it is not noted as shown (#300).
    as_marked = (scrub_held(s, note=False) for s in secrets)
    found_as = {*secrets, *(m for m in as_marked if m.replace(HELD_MARK, "").strip())}
    # Longest first, and of the same length in a fixed order, not the set's: for f2c9936's
    # error, which takes them out one after another (#311).
    ordered = sorted(found_as, key=lambda s: (-len(s), s))
    # A secret that overlaps a held value is removed with it, in one piece, as the held values
    # are removed first and would otherwise leave the secret's other part (#134).
    overlapping = [_secret_pattern(s) for s in ordered if HELD_MARK not in s]
    return _error_bounded(field, value, ordered, budget, overlapping)


def _shows_other(
    error: str | None, bound: str | None, field: str, values: Mapping[str, frozenset[str]]
) -> bool:
    """Whether ``error`` shows a character, or a piece, that ``bound`` does not (see
    shows_other), or any form of one of ``values`` that ``bound`` does not (#134)."""
    if shows_other(_unfenced(error, field), _unfenced(bound, field)):
        return True
    return bool(_shown(error, values) - _shown(bound, values))


def _shows_other_than_any(
    error: str | None,
    bounds: Iterable[str | None],
    field: str,
    values: Mapping[str, frozenset[str]],
) -> bool:
    """Whether ``error`` shows what any of ``bounds`` does not (see _shows_other), each bound
    read once, without a marker the length limit cut (see _uncut). The limit's own marker is read
    as a space in each: its letters are MCParr's, so a bound that ends in it shows none of them,
    and the error none of the bound's text that they spell."""
    error = _untruncated(error)
    text = _unfenced(error, field)
    shown = _shown(error, values)
    read: set[str | None] = set()
    for bound in bounds:
        uncut = _untruncated(_uncut(bound))
        if uncut in read:
            continue
        read.add(uncut)
        if shows_other(text, _unfenced(uncut, field)) or shown - _shown(uncut, values):
            return True
    return False


def _untruncated(error: str | None) -> str | None:
    # ``error`` with the length limit's marker read as a space (see _shows_other_than_any).
    return None if error is None else error.replace(TRUNCATION_MARKER, " ")


def _error_bounded(
    field: str,
    value: str,
    secrets: list[str],
    budget: _TieBudget,
    overlapping: Sequence[re.Pattern[str]] = (),
) -> str | None:
    # A secret that may not be found in the text masks nothing, in any step or order (see
    # _may_be_found), so only those that may be are taken out; but the error is read for a form
    # of any of them (#311).
    plain, marked = _held_marked(value, overlapping)
    taken = _may_be_found(secrets, plain, marked)
    found, at_once = _error_read_whole(field, marked, taken)
    whole = fence(KIND, field, REDACTED, max_length=MESSAGE_LENGTH)
    if at_once and found == whole:
        return whole  # masked whole already (see _Masked), which shows nothing
    # Then what f2c9936 gave for the same text is the bound.
    exact = _error_as_before(field, plain, taken)
    values = _with_forms([*held_values(), *secrets])
    if not at_once:
        return _error_kept(
            field,
            found,
            exact,
            lambda: _error_as_before(field, marked, taken),
            values,
            overlapping=bool(overlapping),
        )
    # The secrets found at once masked other places than taking them out one after another
    # gives. Taken out one after another, in the order of a set for those of a length, they gave
    # f2c9936's error, or these steps' own (the error kept below, see _error_kept), in each
    # order (see _tie_bounds): so this error is given only where it shows no character, piece or
    # form of a value that any of those hides (see _shows_other), as words split by a marker
    # are no more shown; else the whole error is masked, not one of those, which shows a part of
    # a secret that another order hid. Past as many orders, or as much text, as are read, the
    # whole error is masked too. A marker the length limit cuts is left out of both (see
    # _uncut), and of the error given (#311).
    found = _uncut(found)
    bounds = _tie_bounds(
        field, (plain, marked), taken, exact, values, budget, overlapping=bool(overlapping)
    )
    if bounds is None or _shows_other_than_any(found, bounds, field, values):
        return whole
    return found


def _error_kept(
    field: str,
    found: str | None,
    exact: str | None,
    before: Callable[[], str | None],
    values: Mapping[str, frozenset[str]],
    *,
    overlapping: bool,
) -> str | None:
    # The mark lets the passes read a run whole, which masks more, but a run can carry a key or
    # a value past the limit of a pattern that masked it then, and a short held value glued in
    # one was hidden by a pass the run no longer meets: where this error shows a word more often
    # than that one (see shows_more), or any form of a held or network value that one did not, it
    # is not given (#212).
    if not _looser(found, exact, field, values):
        return found
    # Then f2c9936's passes with a secret that overlaps a held value masked with it (#134), as
    # long as that hides all f2c9936's own error did; else the whole error is masked.
    if not overlapping:
        return exact
    shown = before()
    if not _looser(shown, exact, field, values):
        return shown
    return fence(KIND, field, REDACTED, max_length=MESSAGE_LENGTH)


_MARKERS: Final = (REDACTED, REDACTED_EMAIL, REDACTED_HOST, REDACTED_IP, REDACTED_URL)
_TIE_ORDERS: Final = 720
_TIE_SCRUB: Final = 8_000_000
_TIE_READ: Final = 500_000


class _TieBudget:
    """What is left to read for the tie orders of one error (see _tie_bounds): its bound with
    the forms f2c9936 held (see _error) reads them from the same budget, not a second one."""

    def __init__(self) -> None:
        self.scrub = _TIE_SCRUB
        self.read = _TIE_READ


def _tie_bounds(
    field: str,
    texts: tuple[str, str],
    secrets: list[str],
    exact: str | None,
    values: Mapping[str, frozenset[str]],
    budget: _TieBudget,
    *,
    overlapping: bool,
) -> Iterator[str | None] | None:
    """The errors with ``secrets``, each of which may be found, taken out one after another in
    each order they may have been taken in (see _tie_groups), each once: f2c9936's, ``exact``
    first (that error for their order), then these steps' own, as _error_kept gives it. They are
    taken out of ``texts``: the error with the held values marked, without and with a secret
    that overlaps one marked with it. None past _TIE_ORDERS orders, or past what ``budget`` has
    left of _TIE_SCRUB characters a step that takes them out reads for those orders, or of
    _TIE_READ characters the steps after it read for the texts they give (#311)."""
    plain, marked = texts
    groups = _tie_groups(secrets)
    if groups is None:
        return None
    orders = math.prod(math.factorial(len(group)) for group in groups)
    size = max(len(plain), len(marked))
    if orders * size > budget.scrub:
        return None
    budget.scrub -= orders * size
    # These steps took the secrets out of the text with a secret that overlaps a held value
    # marked with it, a mark read as a marker (see _scrub); f2c9936's out of the text without,
    # and with, for the error kept where those steps' error is looser.
    starts = (marked.replace(HELD_MARK, REDACTED), plain, *([marked] if marked != plain else []))
    scrubbed = _tie_texts(groups, starts)
    befores = {text[1]: None for text in scrubbed}
    read = len(befores) - 1 + len({text[0] for text in scrubbed})
    read += len({text[2] for text in scrubbed}) if len(starts) > 2 else 0
    if read * size > budget.read:
        return None
    budget.read -= read * size
    given = _scrub_as_before(plain, [secret for group in groups for secret in group])
    errors_before = {given: exact}

    def error_before(text: str) -> str | None:
        if text not in errors_before:
            errors_before[text] = _error_scrubbed_before(field, text)
        return errors_before[text]

    def bounds() -> Iterator[str | None]:
        yield exact
        yield from (error_before(text) for text in befores)
        errors: dict[str, str | None] = {}
        for own, *others in scrubbed:
            if own not in errors:
                errors[own] = _error_scrubbed(field, _finished(own, note=False))
            yield _error_kept(
                field,
                errors[own],
                error_before(others[0]),
                functools.partial(error_before, others[-1]),
                values,
                overlapping=overlapping,
            )

    return bounds()


def _tie_groups(secrets: list[str]) -> list[list[str]] | None:
    """The secrets, longest first, in groups of a length: f2c9936, and these steps before, took
    those of a length in a set's order, so they may have been taken in any order of each group.
    None where there are more orders than _TIE_ORDERS."""
    groups = [list(tied) for _, tied in itertools.groupby(secrets, key=len)]
    orders = 1
    for group in groups:
        orders *= math.factorial(len(group))
        if orders > _TIE_ORDERS:
            return None
    return groups


def _tie_texts(groups: list[list[str]], starts: tuple[str, ...]) -> list[tuple[str, ...]]:
    """The texts the secrets' steps give from ``starts`` in each order of ``groups``, each set
    of them once: these steps' own from the first (see _scrub), which reads a held value's mark
    as a marker, and f2c9936's from the others. Read a group at a time, so orders that give the
    same texts so far are read on once."""
    level: dict[tuple[str, ...], None] = {starts: None}
    for group in groups:
        level = {
            (
                _one_by_one(texts[0], (secret.replace(HELD_MARK, REDACTED) for secret in order)),
                *(_scrub_as_before(text, order) for text in texts[1:]),
            ): None
            for texts in level
            for order in itertools.permutations(group)
        }
    return list(level)


def _uncut(error: str | None) -> str | None:
    """``error`` without a marker the length limit cut, MCParr's own text: an error that masks
    more fits more markers before the limit, so may cut one where the other does not (#311)."""
    if error is None:
        return None
    head, cut, tail = error.rpartition(TRUNCATION_MARKER)
    start = head.rfind("[")
    part = head[start:]
    if cut and start != -1 and any(m.startswith(part) for m in _MARKERS):
        return head[:start] + cut + tail
    return error


def _looser(
    error: str | None, bound: str | None, field: str, values: Mapping[str, frozenset[str]]
) -> bool:
    """Whether ``error`` shows a word more often than ``bound`` does, or any form of one of
    ``values`` that ``bound`` does not."""
    if shows_more(_unfenced(error, field), _unfenced(bound, field)):
        return True
    return bool(_shown(error, values) - _shown(bound, values))


def _unfenced(error: str | None, field: str) -> str:
    # The text inside the fence, whose markup is MCParr's own and the same in both errors.
    if error is None:
        return ""
    return error.removeprefix(f"<<untrusted:{KIND}.{field}>>").removesuffix(FENCE_CLOSE)


def _held_marked(value: str, overlapping: Sequence[re.Pattern[str]]) -> tuple[str, str]:
    """``value`` with the credentials MCParr holds marked, before anything changes the text, and
    invisible characters out, so none can split a secret: without, and with, any match of
    ``overlapping`` that overlaps one marked with it (#134). Where none is held, the two are
    the same."""
    marked = clean_text(scrub_held(value, also=overlapping))
    if not overlapping or (HELD_MARK not in marked and HELD_MARK not in value):
        return marked, marked
    return clean_text(scrub_held(value)), marked


def _error_read_whole(field: str, marked: str, secrets: list[str]) -> tuple[str | None, bool]:
    # In this order, from the error with the held values marked (see _held_marked): each secret
    # out of the raw text, whole, whatever its shape (a proxy URL); then the redactor (held values
    # again, as cleaned), so an address or a URL is masked whole before a host name in it is;
    # then the local part of an address at a secret, on text the redactor has cut to its limit,
    # with the "@" and the marker left for message() to read again (a value after "="); then what
    # still looks like a host name. Whether the secrets, found at once, masked other places than
    # taking them out one after another would (see _scrub) is returned with it.
    scrubbed, at_once = _scrub(marked, secrets)
    return _error_scrubbed(field, scrubbed), at_once


def _error_scrubbed(field: str, scrubbed: str) -> str | None:
    # The error from the secrets' step on (see _error_read_whole).
    had_mark = HELD_MARK in scrubbed
    text = redact(scrubbed, keep_marks=True)
    text = _LOCAL_PART.sub(_LOCAL_PART_MASK, text)
    text = _LOCAL_PART_ENCODED.sub(_LOCAL_PART_ENCODED_MASK, text)
    if not had_mark:
        return message(KIND, field, _HOST.sub(REDACTED_HOST, text))
    # message() redacts again, which turns the held values' marks into the marker, with the passes
    # for a mark even where the pass above masked every one with the run around it (#212).
    with marked():
        return message(KIND, field, _held_beside_marks(_HOST_MARKED.sub(REDACTED_HOST, text)))


def _error_as_before(field: str, marked: str, secrets: list[str]) -> str | None:
    # f2c9936's error from the error with the held values marked (see _held_marked): with a
    # secret that overlaps a held value removed with it where it is, so the bound shows no part
    # of it either (#134).
    return _error_scrubbed_before(field, _scrub_as_before(marked, secrets))


def _error_scrubbed_before(field: str, scrubbed: str) -> str | None:
    # f2c9936's error from its secrets' step on: the redactor, then the local part of an address
    # at a secret and what still looks like a host name.
    text = redact_as_before(scrubbed, keep_marks=True)
    text = _HOST.sub(REDACTED_HOST, _LOCAL_PART_AS_BEFORE.sub(_LOCAL_PART_MASK, text))
    # As message() would, with f2c9936's redactor.
    if text == "":
        return None
    return fence(KIND, field, redact_as_before(one_line(text)), max_length=MESSAGE_LENGTH)


def _with_forms(values: Iterable[str]) -> dict[str, frozenset[str]]:
    # Each of ``values`` with its forms (see value_forms), made once for every error read.
    return {value: value_forms(value) for value in values}


def _shown(error: str | None, values: Mapping[str, frozenset[str]]) -> set[str]:
    """The values any form of which ``error`` shows, in any case, as written or percent-decoded:
    as a word for a form shorter than 4 characters, anywhere for any other. ``values`` maps each
    to its forms (see _with_forms)."""
    low = f"{error}\n{unquote(error)}".lower() if error is not None else ""
    return {
        value
        for value, forms in values.items()
        if any(
            re.search(rf"(?<![a-z0-9]){re.escape(form)}(?![a-z0-9])", low)
            if len(form) < 4
            else form in low
            for form in forms
        )
    }


# --- autobrr_irc ----------------------------------------------------------------------------------

# A network's channels and a filter's indexers, at most (#43): each list beside a page is capped.
MAX_NESTED: Final = 100


class Channel(ToolItem):
    name: str | None
    enabled: bool | None
    state: str | None
    monitoring: bool | None
    monitoring_since: str | None
    last_announce: str | None
    errors: list[str]


class Network(ToolItem):
    id: int | None
    name: str | None
    enabled: bool | None
    connected: bool | None
    connected_since: str | None
    healthy: bool | None
    errors: list[str]
    channels: list[Channel]
    channels_total: int
    channels_truncated: bool


class Irc(Paged):
    items_field = "networks"

    networks: list[Network]

    def text(self) -> str:
        unhealthy = sum(1 for n in self.networks if n.enabled and not n.healthy)
        lines = [
            f"{KIND} {self.instance}: {self.returned} of {self.total} IRC networks, "
            f"{unhealthy} of these unhealthy"
        ]
        for n in self.networks:
            state = "connected" if n.connected else "not connected"
            if not n.enabled:
                state = "disabled"
            lines.append(f"{n.name}: {state}, healthy {n.healthy}")
            for c in n.channels:
                lines.append(f"  {c.name}: {c.state or ''}, last announce {c.last_announce}")
            if n.channels_truncated:
                lines.append(f"  ({len(n.channels)} of {n.channels_total} channels)")
        return "\n".join(lines)


def _channel(item: Mapping[str, Any], secrets: list[str]) -> Channel:
    return Channel(
        name=text(KIND, "channel.name", item.get("name")),
        enabled=flag(item.get("enabled")),
        state=word(item.get("state")),
        monitoring=flag(item.get("monitoring")),
        monitoring_since=_time(item.get("monitoring_since")),
        last_announce=_time(item.get("last_announce")),
        errors=_errors("channel.error", item.get("connection_errors"), secrets),
    )


async def irc(context: ToolContext, arguments: PagedInput) -> Irc:
    instance = choose_instance(context, KIND, arguments.instance)
    listed = [
        item
        for item in as_list(await read(context, instance, "irc"), KIND, instance)
        if isinstance(item, dict)
    ]
    # A network's errors, each read twice against f2c9936's held forms (see _error), are read in
    # a worker thread: a long one must not hold up the event loop (#134).
    networks = await anyio.to_thread.run_sync(_networks, listed[: arguments.limit])
    return Irc(
        instance=instance,
        total=len(listed),
        returned=len(networks),
        truncated=len(listed) > len(networks),
        networks=networks,
    )


def _networks(listed: list[dict[str, Any]]) -> list[Network]:
    networks = []
    for item in listed:
        channels = [c for c in _list(item.get("channels")) if isinstance(c, dict)]
        secrets = _secrets(item)
        networks.append(
            Network(
                id=whole(item.get("id")),
                name=text(KIND, "network.name", item.get("name")),
                enabled=flag(item.get("enabled")),
                connected=flag(item.get("connected")),
                connected_since=_time(item.get("connected_since")),
                healthy=flag(item.get("healthy")),
                errors=_errors("network.error", item.get("connection_errors"), secrets),
                channels=[_channel(c, secrets) for c in channels[:MAX_NESTED]],
                channels_total=len(channels),
                channels_truncated=len(channels) > MAX_NESTED,
            )
        )
    return networks


def _list(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


# --- autobrr_filters ------------------------------------------------------------------------------

# The match fields of ``domain.Filter`` (internal/domain/filter.go) that are returned when set.
# Not here: ``external`` (exec commands, webhooks), ``actions`` (projected below),
# ``notifications``, ``indexers`` (names only, below), and the bookkeeping fields.
MATCH_FIELDS: Final = (
    "min_size", "max_size", "delay", "max_downloads", "max_downloads_unit",
    "match_releases", "except_releases", "use_regex", "match_release_groups",
    "except_release_groups", "announce_types", "scene", "origins", "except_origins", "bonus",
    "freeleech", "freeleech_percent", "smart_episode", "shows", "seasons", "episodes",
    "resolutions", "codecs", "sources", "containers", "match_hdr", "except_hdr", "match_other",
    "except_other", "years", "months", "days", "artists", "albums", "match_release_types",
    "except_release_types", "formats", "quality", "media", "perfect_flac", "cue", "log",
    "log_score", "match_categories", "except_categories", "match_uploaders", "except_uploaders",
    "match_record_labels", "except_record_labels", "match_language", "except_language", "tags",
    "except_tags", "tags_any", "except_tags_any", "tags_match_logic", "except_tags_match_logic",
    "match_release_tags", "except_release_tags", "use_regex_release_tags", "match_description",
    "except_description", "use_regex_description", "min_seeders", "max_seeders", "min_leechers",
    "max_leechers",
)  # fmt: skip
MAX_LIST: Final = 50

type MatchValue = bool | int | float | str | list[str]


class FiltersInput(PagedInput):
    id: int | None = Field(
        default=None, ge=1, le=2_000_000_000, description="One filter's match fields and actions"
    )


class Action(ToolItem):
    name: str | None
    type: str | None
    enabled: bool | None


class Filter(ToolItem):
    id: int | None
    name: str | None
    enabled: bool | None
    priority: int | None
    indexers: list[str]
    indexers_total: int
    indexers_truncated: bool
    actions_count: int | None
    actions_enabled_count: int | None
    # Only for one filter, read by its id.
    match: dict[str, MatchValue] | None = None
    actions: list[Action] | None = None


class Filters(Paged):
    items_field = "items"

    items: list[Filter]

    def text(self) -> str:
        lines = [f"{KIND} {self.instance}: {self.returned} of {self.total} filters"]
        for f in self.items:
            state = "enabled" if f.enabled else "disabled"
            lines.append(f"{f.id} {f.name} ({state}, priority {f.priority})")
            for key, value in (f.match or {}).items():
                lines.append(f"  {key}: {value}")
            for a in f.actions or []:
                lines.append(f"  action {a.name} ({a.type}, enabled {a.enabled})")
        return "\n".join(lines)


def _match_value(key: str, value: object) -> MatchValue | None:
    """A set match field: a true flag, a non-zero number, non-empty text or a non-empty list."""
    if isinstance(value, bool):
        return True if value else None
    if isinstance(value, int | float):
        found = number(value) if isinstance(value, float) else value
        return found if found else None
    if isinstance(value, str):
        return text(KIND, f"filter.{key}", value)
    if isinstance(value, list):
        values = (text(KIND, f"filter.{key}", v) for v in value[:MAX_LIST])
        kept = [v for v in values if v is not None]
        return kept or None
    return None


def _filter(item: Mapping[str, Any], *, detail: bool) -> Filter:
    indexers = [i for i in _list(item.get("indexers")) if isinstance(i, dict)]
    names = (text(KIND, "indexer.name", i.get("name")) for i in indexers[:MAX_NESTED])
    match: dict[str, MatchValue] | None = None
    actions: list[Action] | None = None
    if detail:
        match = {}
        for key in MATCH_FIELDS:
            value = _match_value(key, item.get(key))
            if value is not None:
                match[key] = value
        listed = item.get("actions")
        actions = [
            Action(
                name=text(KIND, "action.name", a.get("name")),
                type=word(a.get("type")),
                enabled=flag(a.get("enabled")),
            )
            for a in (listed if isinstance(listed, list) else [])
            if isinstance(a, dict)
        ]
    return Filter(
        id=whole(item.get("id")),
        name=text(KIND, "filter.name", item.get("name")),
        enabled=flag(item.get("enabled")),
        priority=whole(item.get("priority")),
        indexers=[name for name in names if name is not None],
        indexers_total=len(indexers),
        indexers_truncated=len(indexers) > MAX_NESTED,
        actions_count=whole(item.get("actions_count")),
        actions_enabled_count=whole(item.get("actions_enabled_count")),
        match=match,
        actions=actions,
    )


async def filters(context: ToolContext, arguments: FiltersInput) -> Filters:
    instance = choose_instance(context, KIND, arguments.instance)
    if arguments.id is not None:
        one = as_dict(
            await read(context, instance, "filter", path={"id": arguments.id}), KIND, instance
        )
        return Filters(
            instance=instance,
            total=1,
            returned=1,
            truncated=False,
            items=[_filter(one, detail=True)],
        )
    listed = [
        i
        for i in as_list(await read(context, instance, "filters"), KIND, instance)
        if isinstance(i, dict)
    ]
    projected = [_filter(i, detail=False) for i in listed[: arguments.limit]]
    return Filters(
        instance=instance,
        total=len(listed),
        returned=len(projected),
        truncated=len(listed) > len(projected),
        items=projected,
    )


# --- autobrr_releases -----------------------------------------------------------------------------


class PushStatus(StrEnum):
    """``ReleasePushStatus`` (internal/domain/release.go)."""

    APPROVED = "approved"
    REJECTED = "rejected"
    ERROR = "error"
    PENDING = "pending"


_PUSH_STATUS: Final = {
    PushStatus.APPROVED: "PUSH_APPROVED",
    PushStatus.REJECTED: "PUSH_REJECTED",
    PushStatus.ERROR: "PUSH_ERROR",
    PushStatus.PENDING: "PENDING",
}


class ReleasesInput(PagedInput):
    push_status: PushStatus | None = Field(
        default=None, description="Only releases with an action push of this status"
    )


class Push(ToolItem):
    action: str | None
    type: str | None
    client: str | None
    status: str | None
    rejections: list[str]
    time: str | None


class Release(ToolItem):
    id: int | None
    time: str | None
    name: str | None
    indexer: str | None
    filter: str | None
    filter_status: str | None
    rejections: list[str]
    protocol: str | None
    size: int | None
    pushes: list[Push]


class Releases(Paged):
    items_field = "items"

    items: list[Release]

    def text(self) -> str:
        lines = [f"{KIND} {self.instance}: {self.returned} of {self.total} releases"]
        for r in self.items:
            pushes = ", ".join(f"{p.action} {p.status}" for p in r.pushes)
            lines.append(f"{r.time} {r.name} [{r.indexer}] {r.filter_status} {pushes}".rstrip())
        return "\n".join(lines)


def _push(item: Mapping[str, Any]) -> Push:
    return Push(
        action=text(KIND, "action.name", item.get("action")),
        type=word(item.get("type")),
        client=text(KIND, "client.name", item.get("client")),
        status=word(item.get("status")),
        rejections=_errors("push.rejection", item.get("rejections")),
        time=_time(item.get("timestamp")),
    )


async def releases(context: ToolContext, arguments: ReleasesInput) -> Releases:
    instance = choose_instance(context, KIND, arguments.instance)
    query: dict[str, int | str] = {"limit": arguments.limit}
    if arguments.push_status is not None:
        query["push_status"] = _PUSH_STATUS[arguments.push_status]
    page = as_dict(await read(context, instance, "releases", query=query), KIND, instance)
    items = [i for i in as_list(page.get("data"), KIND, instance) if isinstance(i, dict)]
    count = whole(page.get("count"))
    total = max(count if count is not None else 0, len(items))
    # Read in a worker thread, as each rejection is read twice (see _error) (#134).
    projected = await anyio.to_thread.run_sync(_releases, items[: arguments.limit])
    return Releases(
        instance=instance,
        total=total,
        returned=len(projected),
        truncated=total > len(projected),
        items=projected,
    )


def _releases(items: list[dict[str, Any]]) -> list[Release]:
    projected = []
    for item in items:
        indexer = item.get("indexer")
        pushes = item.get("action_status")
        projected.append(
            Release(
                id=whole(item.get("id")),
                time=_time(item.get("timestamp")),
                name=text(KIND, "release.name", item.get("name")),
                indexer=text(
                    KIND,
                    "indexer.name",
                    indexer.get("name") if isinstance(indexer, dict) else None,
                ),
                filter=text(KIND, "filter.name", item.get("filter")),
                filter_status=word(item.get("filter_status")),
                rejections=_errors("release.rejection", item.get("rejections")),
                protocol=word(item.get("protocol")),
                size=whole(item.get("size")),
                pushes=[
                    _push(p)
                    for p in (pushes if isinstance(pushes, list) else [])
                    if isinstance(p, dict)
                ],
            )
        )
    return projected


TOOLS: Final = (
    ToolSpec(
        name="autobrr_irc",
        title="autobrr IRC",
        description=(
            "Each IRC network autobrr watches, and its channels: connected or not, healthy or "
            "not, last announce, connection errors. Never servers, nicks or passwords."
        ),
        service=KIND,
        input_model=PagedInput,
        output_model=Irc,
        run=irc,
        requests=("irc",),
    ),
    ToolSpec(
        name="autobrr_filters",
        title="autobrr filters",
        description=(
            "autobrr's filters: name, enabled, priority, indexers, action counts. With an id, "
            "that filter's set match fields and its actions' names and types. Never a download "
            "client's settings, an exec command or a webhook."
        ),
        service=KIND,
        input_model=FiltersInput,
        output_model=Filters,
        run=filters,
        requests=("filters", "filter"),
    ),
    ToolSpec(
        name="autobrr_releases",
        title="autobrr releases",
        description=(
            "Releases autobrr saw, newest first: the filter that matched or the rejections, and "
            "each action push and its status. Never a download or info URL."
        ),
        service=KIND,
        input_model=ReleasesInput,
        output_model=Releases,
        run=releases,
        requests=("releases",),
    ),
)

AUTOBRR: Final = ServiceKind(
    schema=SCHEMA,
    request_list=REQUESTS,
    probe=probe,
    probe_requests=("config",),
    headers=headers,
    tools=TOOLS,
)
