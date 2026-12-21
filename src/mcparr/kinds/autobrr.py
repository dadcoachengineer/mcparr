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
from bisect import bisect_left, bisect_right
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping, Sequence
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
from mcparr.safety.fence import FENCE_CLOSE, clean_text, fence, one_line
from mcparr.safety.redact import (
    HELD_MARK,
    JWT_SHAPE,
    REDACTED,
    REDACTED_EMAIL,
    REDACTED_HOST,
    held_bounded,
    held_values,
    holds_held,
    mark_room,
    marked,
    redact,
    redact_as_before,
    scrub_held,
    shows_more,
    shows_other,
    unnoted,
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


def _scrub(value: str, secrets: Iterable[str], *, one_run: bool = True) -> tuple[str, bool]:
    # Each secret is found with the bracketed marker as the edge of every value removed before it
    # (a mark's letters would join a short value or a held one to its neighbour), and the held
    # values are found again with those edges. Only then does every marker become the held values'
    # letters-only mark, so the redactor reads the run around it whole (a token, a "Bearer" value)
    # and masks it all (#212); redact() turns the mark into the marker last. With ``one_run``,
    # secrets that overlap are first masked as one run (see _masked_as_one), and whether any did
    # is returned with the text.
    value = value.replace(HELD_MARK, REDACTED)
    forms = [secret.replace(HELD_MARK, REDACTED) for secret in secrets]
    patterns = [_secret_pattern(form) for form in forms]
    spans = _cut_spans(value, forms, patterns) if one_run else None
    if spans is not None:
        value = _masked_as_one(value, forms, spans)
    for pattern in patterns:
        value = pattern.sub(REDACTED, value)
    value = _TOKEN_AFTER_VALUE.sub(REDACTED, scrub_held(value))
    return value.replace(REDACTED, HELD_MARK), spans is not None


def _secret_pattern(secret: str) -> re.Pattern[str]:
    # A network secret in any case; one shorter than 4 characters only as a word (a nick with
    # IRC's suffixes after it).
    return re.compile(_secret_start(secret) + _secret_end(secret), re.IGNORECASE)


def _secret_start(secret: str) -> str:
    # The secret, after no letter or digit if it is shorter than 4 characters.
    return re.escape(secret) if len(secret) >= 4 else rf"(?<![A-Za-z0-9]){re.escape(secret)}"


def _secret_end(secret: str) -> str:
    # After a secret shorter than 4 characters, no letter or digit but a nick's digits.
    if len(secret) >= 4:
        return ""
    suffix = "" if secret.isdigit() else _NICK_SUFFIX
    return rf"(?={suffix}(?![A-Za-z0-9]))"


def _cut_spans(
    value: str, secrets: Sequence[str], patterns: Sequence[re.Pattern[str]]
) -> list[tuple[int, int]] | None:
    """Where each secret is found in ``value``, overlapping ones too, if one starts inside another
    and ends past it (or inside another occurrence of itself); else None. Removed one after
    another, such secrets leave a part of one, which part depending on their order (#311). Past
    _SPANS of them, one span, the whole text, so a text built to be slow is masked whole."""
    joined = _joined(frozenset(secrets))
    if joined is None or joined.search(value) is None:
        return None
    spans: list[tuple[int, int]] = []
    for pattern in patterns:
        for span in _found(value, pattern):
            spans.append(span)
            if len(spans) > _SPANS:
                return [(0, len(value))]
    reach = -1
    for start, end in sorted(spans, key=lambda span: (span[0], -span[1])):
        if start < reach < end:
            return spans
        reach = max(reach, end)
    return None


# At most this many occurrences of the secrets are read to mask those that overlap as one run.
_SPANS: Final = 1000


@functools.lru_cache(maxsize=256)
def _joined(secrets: frozenset[str]) -> re.Pattern[str] | None:
    """What two of ``secrets`` read where the second starts inside the first and ends past it (a
    secret may be both), as one pattern that every such overlap matches; None if no two can. Only
    a text this finds is searched for each secret's every occurrence."""
    runs = {
        first + second[size:]
        for first in secrets
        for second in secrets
        for size in range(1, min(len(first), len(second)))
        if _may_match(first[-size:], second[:size])
    }
    if not runs:
        return None
    return re.compile("|".join(re.escape(run) for run in sorted(runs)), re.IGNORECASE)


def _may_match(first: str, second: str) -> bool:
    """Whether ``first`` and ``second`` may match the same text in any case: equal in lower case,
    upper case or case-folded, or with a character one of those changes the length of."""
    for form in (str.lower, str.upper, str.casefold):
        one, other = form(first), form(second)
        if len(one) != len(first) or len(other) != len(second) or one == other:
            return True
    return False


def _found(value: str, pattern: re.Pattern[str]) -> Iterator[tuple[int, int]]:
    """Each match of ``pattern`` in ``value``, overlapping ones too."""
    for match in re.finditer(rf"(?=({pattern.pattern}))", value, flags=pattern.flags):
        yield match.start(), match.end(1)


def _masked_as_one(value: str, secrets: Sequence[str], spans: list[tuple[int, int]]) -> str:
    # Every occurrence of every secret (``spans``), overlapping ones too, masked as one run.
    # Replaced one secret after another, the secret masked second is no longer found whole and its
    # other part shows: which part depended on which of two values of the same length came first,
    # and so on the hash seed (#311). The run takes in a held value that overlaps it, and a secret
    # shorter than 4 characters that is a word but for the run, that overlaps it or is beside it
    # (as removing one after another finds it beside the marker); then again, with the run they
    # make.
    held = [
        re.compile(re.escape(form), re.IGNORECASE)
        for value_held in held_values()
        for form in value_forms(value_held)
        if form
    ]
    short = [
        (
            re.compile(re.escape(secret), re.IGNORECASE),
            re.compile(_secret_start(secret), re.IGNORECASE),
            re.compile(re.escape(secret) + _secret_end(secret), re.IGNORECASE),
            not secret.isdigit(),
        )
        for secret in secrets
        if len(secret) < 4
    ]
    run = _merged(spans)
    while True:
        starts = [start for start, _ in run]
        added = [
            span for form in held for span in _found(value, form) if _overlaps(run, starts, *span)
        ]
        for literal, as_start, as_end, nick in short:
            for start, end in _found(value, literal):
                digits = len(value) - len(value[end:].lstrip("0123456789")) if nick else end
                before = _within(run, starts, start, starting=True)
                after = _within(run, starts, end) or _within(run, starts, digits)
                if not (before or after or _overlaps(run, starts, start, end)):
                    continue
                if (before or as_start.match(value, start)) and (
                    after or as_end.match(value, start)
                ):
                    added.append((start, end))
        joined = _merged([*run, *added])
        if joined == run:
            break
        run = joined
    pieces = []
    shown = 0
    for start, end in run:
        pieces += [value[shown:start], REDACTED]
        shown = end
    return "".join(pieces) + value[shown:]


def _within(
    run: list[tuple[int, int]], starts: list[int], at: int, *, starting: bool = False
) -> bool:
    """Whether a value that ends at ``at`` (or, ``starting``, starts there) has one of ``run`` on
    that side: ``at`` from its start to its end (or after its start and not after its end)."""
    index = (bisect_left(starts, at) if starting else bisect_right(starts, at)) - 1
    return index >= 0 and run[index][1] >= at


def _overlaps(run: list[tuple[int, int]], starts: list[int], start: int, end: int) -> bool:
    """Whether ``start`` to ``end`` overlaps one of ``run`` (``starts`` their starts)."""
    index = bisect_left(starts, end) - 1
    return index >= 0 and run[index][1] > start


def _merged(spans: Iterable[tuple[int, int]]) -> list[tuple[int, int]]:
    """``spans`` in order, each that overlaps the one before joined to it."""
    merged: list[tuple[int, int]] = []
    for start, end in sorted(spans):
        if merged and start < merged[-1][1]:
            merged[-1] = (merged[-1][0], max(merged[-1][1], end))
        else:
            merged.append((start, end))
    return merged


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
    masked: str | None = fence(KIND, field, REDACTED, max_length=MESSAGE_LENGTH)

    def shows(error: str | None, bound: str | None) -> bool:
        return _shows_other(error, bound, field, [*held_values(), *secrets])

    def made(order: Mapping[str, int] | None = None) -> str | None:
        return held_bounded(
            lambda: _error_marked(field, value, secrets, order), masked, shows=shows
        )

    orders = _orders(value, secrets)
    if orders is None:
        return masked
    if not orders:
        return made()
    # Where secrets overlap, or the order of two of the same length may matter, the error the
    # steps before #311 gave depended on their order (#311). This one is given only where it shows
    # nothing that one hides under any of the orders; else the whole error is. Each is read without
    # noting a user name, and this one is read again, to be given, to note the names it shows
    # (#300).
    with unnoted():
        error = made()
        if any(shows(error, made(order)) for order in orders):
            return masked
    return made()


def _found_as(secrets: Iterable[str]) -> set[str]:
    # Each secret also as it reads once a held value in it is marked, so it is still found whole;
    # not one that is only marks, which the held values already cover and a host name may hold.
    # A secret read, not returned: a user name found in it is not noted as shown (#300).
    secrets = list(secrets)
    as_marked = (scrub_held(s, note=False) for s in secrets)
    return {*secrets, *(m for m in as_marked if m.replace(HELD_MARK, "").strip())}


def _error_marked(
    field: str, value: str, secrets: list[str], order: Mapping[str, int] | None = None
) -> str | None:
    found_as = _found_as(secrets)
    # Longest first, and of the same length in a fixed order, not the set's (#311); or, for the
    # error the steps before #311 give under one order (see _orders), in that order, with them.
    if order is None:
        ordered = sorted(found_as, key=lambda s: (-len(s), s))
    else:
        ordered = sorted(found_as, key=lambda s: (-len(s), order.get(s, len(order)), s))
    # A secret that overlaps a held value is removed with it, in one piece, as the held values
    # are removed first and would otherwise leave the secret's other part (#134).
    overlapping = [_secret_pattern(s) for s in ordered if HELD_MARK not in s]
    return _error_bounded(field, value, ordered, overlapping, one_run=order is None)


# At most this many orders of the secrets of the same length are read (see _orders).
_ORDERS: Final = 24


def _orders(value: str, secrets: list[str]) -> list[dict[str, int]] | None:
    """The orders of the secrets that _error bounds its error by, each a rank for those of the
    same length whose order may matter (see _may_matter): none where no secrets overlap and the
    order of none matters, as the steps before #311 then give this error in every order; one,
    with no rank, where they overlap but the order of none matters; None where there are more
    than _ORDERS, or more than _SPANS occurrences of secrets that overlap."""
    found_as = _found_as(secrets)
    forms = [s.replace(HELD_MARK, REDACTED) for s in found_as]
    lengths = Counter(len(s) for s in found_as)
    tied = sorted(s for s in found_as if lengths[len(s)] > 1)
    raw = _joined(frozenset(secrets))
    if not any(map(_touches_mark, tied)) and raw is None and _joined(frozenset(forms)) is None:
        return []
    ordered = sorted(found_as, key=lambda s: (-len(s), s))
    overlapping = [_secret_pattern(s) for s in ordered if HELD_MARK not in s]
    plain = clean_text(value)
    text = clean_text(scrub_held(value, also=overlapping, note=False)).replace(HELD_MARK, REDACTED)
    # The secrets as the text they are removed from reads them, and as written in the raw text,
    # where the values held f2c9936 found fewer forms of may leave them overlapping (#134).
    spans = _cut_spans(text, forms, [_secret_pattern(f) for f in forms])
    if spans is not None and len(spans) == 1:
        return None
    cut = spans is not None or (raw is not None and raw.search(plain) is not None)
    found: dict[int, list[str]] = {}
    for secret in tied:
        if _may_matter(secret, text, plain, cut=cut):
            found.setdefault(len(secret), []).append(secret)
    groups = [group for group in found.values() if len(group) > 1]
    if not cut and not groups:
        return []
    if math.prod(math.factorial(len(group)) for group in groups) > _ORDERS:
        return None
    return [
        {secret: at for group in choice for at, secret in enumerate(group)}
        for choice in itertools.product(*(itertools.permutations(group) for group in groups))
    ]


def _may_matter(secret: str, text: str, plain: str, *, cut: bool) -> bool:
    """Whether the order ``secret`` is removed in, among those of its length, may matter: it may
    be found across a marker or a held value's mark (see _touches_mark), or secrets overlap
    (``cut``) and it is in ``text`` (the held values marked) or ``plain``, in any case. Secrets of
    the same length that overlap none and touch no mark are each found whole in any order."""
    if _touches_mark(secret):
        return True
    if not cut:
        return False
    form = secret.replace(HELD_MARK, REDACTED)
    return bool(
        re.search(re.escape(form), text, re.IGNORECASE)
        or re.search(re.escape(secret), plain, re.IGNORECASE)
    )


def _touches_mark(secret: str) -> bool:
    """Whether ``secret`` may be found across the marker or a held value's mark, which the steps
    that remove the secrets write: it has a bracket, is inside one, holds the mark, or starts
    with the mark's end or ends with its start."""
    low = secret.lower()
    return (
        "[" in low
        or "]" in low
        or low in REDACTED.lower()
        or low in HELD_MARK
        or HELD_MARK in low
        or any(
            low.endswith(HELD_MARK[:size]) or low.startswith(HELD_MARK[size:])
            for size in range(1, len(HELD_MARK))
        )
    )


def _shows_other(error: str | None, bound: str | None, field: str, values: list[str]) -> bool:
    """Whether ``error`` shows a character, or a piece, that ``bound`` does not (see
    shows_other), or any form of one of ``values`` that ``bound`` does not (#134)."""
    if shows_other(_unfenced(error, field), _unfenced(bound, field)):
        return True
    return bool(_shown(error, values) - _shown(bound, values))


def _error_bounded(
    field: str,
    value: str,
    secrets: list[str],
    overlapping: Sequence[re.Pattern[str]] = (),
    *,
    one_run: bool = True,
) -> str | None:
    found, cut = _error_read_whole(field, value, secrets, overlapping, one_run=one_run)
    if cut:
        # Secrets overlap, and this error masks them as one run: _error bounds it by what the
        # steps before #311 give under each order of them (#311).
        return found
    # Then what f2c9936 gave for the same text is the bound. The mark lets the passes read a run
    # whole, which masks more, but a run can carry a key or a value past the limit of a pattern
    # that masked it then, and a short held value glued in one was hidden by a pass the run no
    # longer meets: where this error shows a word more often than that one (see shows_more), or
    # any form of a held or network value that one did not, it is not given (#212).
    exact = _error_as_before(field, value, secrets)
    values = [*held_values(), *secrets]
    if not _looser(found, exact, field, values):
        return found
    # Then f2c9936's passes with a secret that overlaps a held value masked with it (#134), as
    # long as that hides all f2c9936's own error did; else the whole error is masked.
    if not overlapping:
        return exact
    before = _error_as_before(field, value, secrets, overlapping)
    if not _looser(before, exact, field, values):
        return before
    return fence(KIND, field, REDACTED, max_length=MESSAGE_LENGTH)


def _looser(error: str | None, bound: str | None, field: str, values: list[str]) -> bool:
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


def _error_read_whole(
    field: str,
    value: str,
    secrets: list[str],
    overlapping: Sequence[re.Pattern[str]] = (),
    *,
    one_run: bool = True,
) -> tuple[str | None, bool]:
    # In this order: the credentials MCParr holds, with any secret that overlaps one, before
    # anything changes the text; invisible characters out, so none can split a secret; each
    # secret out of the raw text, whole, whatever its shape (a proxy URL); then the redactor (held
    # values again, as cleaned), so an address or a URL is masked whole before a host name in it
    # is; then the local part of an address at a secret, on text the redactor has cut to its
    # limit, with the "@" and the marker left for message() to read again (a value after "=");
    # then what still looks like a host name. Whether secrets that overlap were masked as one run
    # (see _scrub) is returned with the error.
    scrubbed, cut = _scrub(
        clean_text(scrub_held(value, also=overlapping)), secrets, one_run=one_run
    )
    had_mark = HELD_MARK in scrubbed
    text = redact(scrubbed, keep_marks=True)
    text = _LOCAL_PART.sub(_LOCAL_PART_MASK, text)
    text = _LOCAL_PART_ENCODED.sub(_LOCAL_PART_ENCODED_MASK, text)
    if not had_mark:
        return message(KIND, field, _HOST.sub(REDACTED_HOST, text)), cut
    # message() redacts again, which turns the held values' marks into the marker, with the passes
    # for a mark even where the pass above masked every one with the run around it (#212).
    with marked():
        return message(KIND, field, _held_beside_marks(_HOST_MARKED.sub(REDACTED_HOST, text))), cut


def _error_as_before(
    field: str, value: str, secrets: list[str], overlapping: Sequence[re.Pattern[str]] = ()
) -> str | None:
    # A secret that overlaps a held value is removed with it here too, so the bound shows no
    # part of it either (#134).
    text = redact_as_before(
        _scrub_as_before(clean_text(scrub_held(value, also=overlapping)), secrets), keep_marks=True
    )
    text = _HOST.sub(REDACTED_HOST, _LOCAL_PART_AS_BEFORE.sub(_LOCAL_PART_MASK, text))
    # As message() would, with f2c9936's redactor.
    if text == "":
        return None
    return fence(KIND, field, redact_as_before(one_line(text)), max_length=MESSAGE_LENGTH)


def _shown(error: str | None, values: Iterable[str]) -> set[str]:
    """The values any form of which ``error`` shows, in any case, as written or percent-decoded:
    as a word for a form shorter than 4 characters, anywhere for any other."""
    low = f"{error}\n{unquote(error)}".lower() if error is not None else ""
    return {
        value
        for value in values
        if any(
            re.search(rf"(?<![a-z0-9]){re.escape(form)}(?![a-z0-9])", low)
            if len(form) < 4
            else form in low
            for form in value_forms(value)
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
