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
masked: the server, bouncer and proxy as addresses, the nick and the NickServ account as IRC nicks,
the proxy's user as a user name, and the passwords and an invite command (also word by word) as
credentials. The shared masker finds each in any form it is written in (``mcparr.safety.masker``).
A value under four characters is found only as a word, and with digits after it unless it is digits
alone (an alternative nick such as ``bob2``; a port's digits stay); one of four to seven characters
is found inside a longer word, as autobrr's own rule always did. Anything shaped like a host name is
masked, though not its port number. A name that ends in the extension of a media, subtitle, archive
or torrent file is not one, if a label of it proves it a release or an episode (``release``).
"""

from __future__ import annotations

import bisect
import functools
import itertools
import re
from collections.abc import Callable, Iterable, Mapping
from enum import StrEnum
from typing import Any, Final

import anyio
from pydantic import Field

from mcparr.config import KindSchema
from mcparr.kinds.base import Probe, ServiceKind, clean_version
from mcparr.kinds.common import (
    MESSAGE_LENGTH,
    Paged,
    PagedInput,
    as_app_dict,
    as_dict,
    choose_instance,
    flag,
    get_json,
    number,
    read,
    read_rows,
    text,
    when,
    whole,
    word,
)
from mcparr.kinds.servarr import NoOptions, OffsetInput
from mcparr.masking_policy import ValueKind
from mcparr.outbound.client import ServiceClient
from mcparr.outbound.rules import RequestList, RequestRule
from mcparr.safety.fence import one_line, strip_invisible
from mcparr.safety.links import hide_link_paths
from mcparr.safety.masker import (
    _MARKER,
    Category,
    Declared,
    Literal,
    Masker,
    _as_much_as_redact,
    held_masker,
    marked,
)
from mcparr.safety.redact import (
    HELD_MARK,
    REDACTED,
    REDACTED_EMAIL,
    TRUNCATED,
    _last_step,
    current_held,
    redact,
)
from mcparr.safety.redact import marked as marked_passes
from mcparr.safety.release_names import HOST_NAME, HOST_NAME_MARKED, keep_known_names
from mcparr.safety.shown import declare, declared_names
from mcparr.tools.registry import ToolContext, ToolItem, ToolOutput, ToolSpec

KIND: Final = "autobrr"
MAX_ERRORS: Final = 5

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
# The local part and any labels before the secret are masked; the "@" and the marker stay, so
# message() redacts a value after it ("[REDACTED] = ...") again.
_LOCAL_PART_MASK: Final = REDACTED + "@"
# A percent-encoded "@" is masked with the local part, not written as "@", so a URL's user
# information still ends where it did, and no "%40" is left to show as a word of its own.
_LOCAL_PART_ENCODED_MASK: Final = REDACTED

# The fields of an IRC network (``domain.IrcNetworkWithHealth``) that identify it or its account,
# and what each is: a server and a bouncer are addresses, a nick is a nick, a password is a
# credential, an invite command is read as one (the bot it names is not secret, its key is).
_NETWORK_VALUES: Final = {
    "server": Category.ADDRESS,
    "pass": Category.CREDENTIAL,
    "nick": Category.IRC_NICK,
    "current_nick": Category.IRC_NICK,
    "preferred_nick": Category.IRC_NICK,
    "invite_command": Category.CREDENTIAL,
    "bouncer_addr": Category.ADDRESS,
}
_NESTED_VALUES: Final = {
    "auth": {"account": Category.IRC_NICK, "password": Category.CREDENTIAL},
    "proxy": {
        "name": Category.ADDRESS,
        "addr": Category.ADDRESS,
        "user": Category.USER_NAME,
        "pass": Category.CREDENTIAL,
    },
}
# An invite command (``PRIVMSG Bot !invite user key``) is also split into its words, because a
# rejection names the bot and can echo the key (internal/irc/handler.go). These words are IRC
# verbs, not secrets, and are left in the text.
_INVITE_SPLIT: Final = re.compile(r"[\s;,]+")
_IRC_VERBS: Final = frozenset({"privmsg", "notice", "msg", "/msg", "invite", "!invite"})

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
            free_query=frozenset({"limit", "offset", "push_status"}),
        ),
    ),
)


def headers(credentials: Mapping[str, str]) -> Mapping[str, str]:
    return {"X-API-Token": credentials["api_key"]}


async def probe(client: ServiceClient) -> Probe:
    config = as_app_dict(await get_json(client, "config"), KIND, client.instance, "version")
    return Probe(version=clean_version(config.get("version")))


def _time(value: object) -> str | None:
    """A Go ``time.Time``; its zero value (year 1) means never."""
    moment = when(value)
    return None if moment is None or moment.startswith("0001-") else moment


def _literal(value: str, category: Category) -> Literal:
    """A network value as autobrr has always found it: one of four to seven characters inside a
    longer word, as a credential of that length is; one under four as a word with digits after it
    (an alternative nick, ``bob2``). The masker reads a value of digits alone only as a word, so a
    port's digits stay. Two values that are the same word have the same flags whatever their
    category, so the one a setting leaves hidden finds what the other would (#208)."""
    return Literal(value, category, anywhere=len(value) >= 4, digits_after=len(value) < 4)


def _declared(network: Mapping[str, Any]) -> Declared:
    """The values of a network's identifying fields, each with its category, and every word of its
    invite command, merged with the names the call has declared (see :func:`declare`). The same
    whatever the order the fields are read in: the masker finds each value on its own (#311)."""
    found = [(network.get(key), category) for key, category in _NETWORK_VALUES.items()]
    for key, fields in _NESTED_VALUES.items():
        nested = network.get(key)
        if isinstance(nested, dict):
            found.extend((nested.get(name), category) for name, category in fields.items())
    invite = network.get("invite_command")
    if isinstance(invite, str):
        found.extend(
            (w, Category.CREDENTIAL)
            for w in _INVITE_SPLIT.split(invite)
            if w.casefold() not in _IRC_VERBS
        )
    literals = {
        _literal(value, category)
        for value, category in found
        if isinstance(value, str) and value.strip()
    }
    names = declared_names()
    if names is not None:
        literals.update(names.literals)
    return Declared(tuple(literals))


def _nicks(network: Mapping[str, Any]) -> list[object]:
    """The values of a network that are IRC nicks: its own, and its NickServ account's."""
    auth = network.get("auth")
    found = [network.get(key) for key, kind in _NETWORK_VALUES.items() if kind is Category.IRC_NICK]
    if isinstance(auth, dict):
        found.extend(
            auth.get(name)
            for name, kind in _NESTED_VALUES["auth"].items()
            if kind is Category.IRC_NICK
        )
    return found


# How much of a text the kind's own pass reads: as much as the redactor reads of a text.
READ_AGAIN: Final = 65_536
# How many times a text is read again for a short value that a value taken out beside it has
# made a word: the first pass finds every value the text holds as a word, so one more finds those
# the first made words, and a third none (a value is a word only if both neighbours end it).
MAX_AGAIN: Final = 3


def _beside_markers(masker: Masker, masked: str) -> str:
    """``masked`` with every value of ``masker`` that the markers in it make a word: ``bob`` in
    ``bob[REDACTED]``, where the server glued to it was taken out first, as autobrr's own passes
    read it when each value was removed in turn. The letters of a marker are not read."""
    for _ in range(MAX_AGAIN):
        edges = [m.span() for m in _MARKER.finditer(masked)]
        if not edges:
            return masked
        starts = [start for start, _ in edges]
        spans = [
            span
            for span in masker.spans(masked)
            if not _inside(starts, edges, span.start, span.end)
        ]
        if not spans:
            return masked
        masked = marked(masked, spans, REDACTED)
    return masked


def _inside(starts: list[int], edges: list[tuple[int, int]], start: int, end: int) -> bool:
    """Whether ``start:end`` shares a character with a marker of ``edges``."""
    at = bisect.bisect_right(starts, start) - 1
    return (at >= 0 and edges[at][1] > start) or (at + 1 < len(edges) and edges[at + 1][0] < end)


def _hosts(masked: str, names: tuple[str, ...] = ()) -> str:
    """The local part of an address at a value taken out, and what still looks like a host name,
    masked, and then the redactor over it once more, as the error went through ``message()``
    when each value was taken out in turn: a run after ``=``, beside a marker, is a value to it.
    It runs on what the masker gave, where a marker stands for a value taken out: a host name is
    read through one, as it always was (``edge.[REDACTED].example`` is one host name)."""
    # The redactor first, on the marker as it is written: a key's name is shorter by it than by a
    # value's own letters, and an address it finds is read before the passes below cut one.
    # The last step too, which is over the answer at the end and reads a login before the pass for
    # a host name cuts it.
    marked_text = _last_step(redact(masked)).replace(REDACTED, HELD_MARK)
    marked_text = _LOCAL_PART.sub(_LOCAL_PART_MASK, marked_text)
    marked_text = _LOCAL_PART_ENCODED.sub(_LOCAL_PART_ENCODED_MASK, marked_text)
    marked_text = marked_text.replace(REDACTED, HELD_MARK)
    if HELD_MARK not in marked_text:
        return redact(keep_known_names(HOST_NAME, marked_text, names))
    with marked_passes():
        return redact(keep_known_names(HOST_NAME_MARKED, marked_text, names))


@functools.cache
def _short_pattern(values: tuple[str, ...]) -> re.Pattern[str] | None:
    """The values of a call under 4 characters as autobrr has always found them, in any case: as
    a word judged by ASCII letters and digits, and with digits after it unless the value is
    digits alone (an alternative nick, ``bob2``; a port's digits stay) (#208)."""
    found = sorted(values, key=lambda v: (-len(v), v))
    plain = "|".join(re.escape(v) for v in found if not v.isdigit())
    digits = "|".join(re.escape(v) for v in found if v.isdigit())
    parts = [f"(?:{plain})(?=[0-9]*+(?![A-Za-z0-9]))"] if plain else []
    parts += [f"(?:{digits})(?![A-Za-z0-9])"] if digits else []
    if not parts:
        return None
    return re.compile(rf"(?<![A-Za-z0-9])(?:{'|'.join(parts)})", re.IGNORECASE)


def _short(pattern: re.Pattern[str] | None, masked: str) -> str:
    """``masked`` with each short value in it masked, read between the markers: a marker is an
    edge, as it was when each value was taken out in turn."""
    if pattern is None:
        return masked
    pieces: list[str] = []
    done = 0
    for marker in _MARKER.finditer(masked):
        pieces += (pattern.sub(REDACTED, masked[done : marker.start()]), marker.group())
        done = marker.end()
    pieces.append(pattern.sub(REDACTED, masked[done:]))
    return "".join(pieces)


def _own_passes(
    masker: Masker, short: re.Pattern[str] | None, masked: str, names: tuple[str, ...] = ()
) -> str:
    """The kind's own passes over ``masked``: a value a marker makes a word, a short value as it
    has always been found, then the local part, host names and the redactor once more."""
    masked = _short(short, _beside_markers(masker, masked))
    # The path of a link, where a tracker's passkey stands, never shows (#444).
    masked = hide_link_paths(masked, REDACTED)
    # A host name taken out can leave a short value standing beside its marker: a word again.
    return _short(short, _hosts(masked, names))


def _after(
    declared: Declared | None, known: tuple[str, ...] = ()
) -> Callable[[str], Callable[[str], str]]:
    """For an error read with ``declared`` (or, with none, the call's declared names), the pass
    of the kind's own for each text: it runs on what the masker gave (see
    :func:`mcparr.kinds.common.text`) and is given the text as it was read.

    It also writes the error as autobrr's passes always did, each value taken out first and the
    other passes after it, where the text is short enough to read twice, and masks whatever that
    hides and the masker's answer does not: a key's name the marker keeps within the redactor's
    limit, where the value's own letters would not, and an address the redactor reads before the
    word beside it."""
    names = declared if declared is not None else declared_names()
    values = (lit.value for lit in (names.literals if names else ()) if len(lit.value) < 4)
    short = _short_pattern(tuple(sorted(set(values))))

    def reading(original: str) -> Callable[[str], str]:
        def then(masked: str) -> str:
            held = current_held()
            masker = held_masker(held) if names is None else names.masker(frozenset(), held)
            line = one_line(original)
            if len(line) > READ_AGAIN or len(masked) > READ_AGAIN:
                # Only what can be shown is read again: the redactor reads no more than this. The
                # notice of a cut text, which has spaces of its own, stays as it is.
                body = masked.removesuffix(TRUNCATED)
                at = len(body)
                if at > READ_AGAIN:
                    at = body.rfind(" ", READ_AGAIN // 2, READ_AGAIN) + 1 or READ_AGAIN
                return _own_passes(masker, short, body[:at], known) + masked[at:]
            answer = _own_passes(masker, short, masked, known)
            if "[REDACTED" in line:
                return answer
            plain = _own_passes(masker, short, marked(line, masker.spans(line), REDACTED), known)
            written = _as_much_as_redact(line, answer, (plain,))
            return REDACTED if written is None else written

        return then

    return reading


def _straddling(declared: Declared | None, line: str) -> Declared | None:
    """``declared``, with a value of its own for each place in ``line`` where a value under four
    characters stands beside a value taken out (or in one), as one run with it. autobrr's passes
    took the values out one after the other, so a short value that a longer one's end, or its
    marker, made a word was found; the masker, which reads every value of the text as it stands,
    does not find it (``kys`` where its last letter is another value). The run is a value of this
    text only: the short value is not found anywhere else for it."""
    shorts = [lit for lit in declared.literals if not lit.anywhere] if declared else []
    if not shorts or declared is None:
        return declared
    head = strip_invisible(one_line(line))[:READ_AGAIN]
    hidden = bytearray(len(head) + 2)
    for span in declared.masker(frozenset(), current_held()).spans(head):
        hidden[span.start : span.end] = b"\x01" * (span.end - span.start)
    if not any(hidden):
        return declared
    runs: dict[str, Literal] = {}
    for lit in shorts:
        size = len(lit.value)
        digits = not lit.value.isdigit()
        for found in re.finditer(f"(?=({re.escape(lit.value)}))", head, re.IGNORECASE):
            start = found.start()
            end = start + size
            if all(hidden[start:end]) or not any(hidden[max(0, start - 1) : end + 1]):
                continue
            while digits and end < len(head) and head[end] in "0123456789":
                end += 1
            before_edge = start == 0 or hidden[start - 1] or not _ascii_alnum(head[start - 1])
            after_edge = end >= len(head) or hidden[end] or not _ascii_alnum(head[end])
            if not (before_edge and after_edge):
                continue
            while start > 0 and hidden[start - 1]:
                start -= 1
            while end < len(head) and hidden[end]:
                end += 1
            runs[head[start:end]] = Literal(head[start:end], lit.category, anywhere=True)
    if not runs:
        return declared
    return Declared((*declared.literals, *runs.values()))


def _ascii_alnum(char: str) -> bool:
    return char.isascii() and char.isalnum()


def _errors(
    field: str, value: object, declared: Declared | None = None, release_name: object = None
) -> list[str]:
    texts = (v for v in (value if isinstance(value, list) else []) if isinstance(v, str))
    names = declared if declared is not None else declared_names()
    # The name of the release the lines are about, as the text sees it (see ``_host_names``).
    own_name = (
        (strip_invisible(one_line(release_name)),)
        if isinstance(release_name, str) and release_name.strip()
        else ()
    )

    def read(line: str) -> str | None:
        own = _straddling(names, line)
        return text(
            KIND,
            field,
            line,
            max_length=MESSAGE_LENGTH,
            declared=own if declared is not None else None,
            then=_after(own, own_name)(line),
        )

    # Only as many as are returned are read, so a user name is noted only from those (#300).
    return list(itertools.islice((e for e in map(read, texts) if e is not None), MAX_ERRORS))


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
        unhealthy = sum(1 for n in self.whole().networks if n.enabled and not n.healthy)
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


def _channel(item: Mapping[str, Any], declared: Declared | None = None) -> Channel:
    return Channel(
        name=text(KIND, "channel.name", item.get("name")),
        enabled=flag(item.get("enabled")),
        state=word(item.get("state")),
        monitoring=flag(item.get("monitoring")),
        monitoring_since=_time(item.get("monitoring_since")),
        last_announce=_time(item.get("last_announce")),
        errors=_errors("channel.error", item.get("connection_errors"), declared),
    )


async def irc(context: ToolContext, arguments: PagedInput) -> Irc:
    instance = choose_instance(context, KIND, arguments.instance)
    listed = read_rows(await read(context, instance, "irc"), KIND, instance, "id", "name")
    # A network's errors are read in a worker thread: a long one must not hold up the event loop
    # (#134).
    networks = await anyio.to_thread.run_sync(_networks, listed[: arguments.limit])
    return Irc(
        instance=instance,
        total=len(listed),
        returned=len(networks),
        truncated=len(listed) > len(networks),
        networks=networks,
    )


def _networks(listed: list[dict[str, Any]]) -> list[Network]:
    # The nicks first, so that every text of the call has them masked where a setting hides them.
    declare(ValueKind.IRC_NICK, itertools.chain.from_iterable(_nicks(item) for item in listed))
    networks = []
    for item in listed:
        channels = [c for c in _list(item.get("channels")) if isinstance(c, dict)]
        declared = _declared(item)
        networks.append(
            Network(
                id=whole(item.get("id")),
                name=text(KIND, "network.name", item.get("name")),
                enabled=flag(item.get("enabled")),
                connected=flag(item.get("connected")),
                connected_since=_time(item.get("connected_since")),
                healthy=flag(item.get("healthy")),
                errors=_errors("network.error", item.get("connection_errors"), declared),
                channels=[_channel(c, declared) for c in channels[:MAX_NESTED]],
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


class FiltersInput(OffsetInput):
    narrows = ("id",)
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
    counts_offset_rows = True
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


def _indexer_names(filters: Iterable[Mapping[str, Any]]) -> list[object]:
    """The names of the indexers a filter lists, as many as are returned."""
    return [
        i.get("name")
        for item in filters
        for i in [x for x in _list(item.get("indexers")) if isinstance(x, dict)][:MAX_NESTED]
    ]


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
        one = as_app_dict(
            await read(context, instance, "filter", path={"id": arguments.id}),
            KIND,
            instance,
            "id",
            "name",
        )
        declare(ValueKind.TRACKER_NAME, _indexer_names([one]))
        return Filters(
            instance=instance,
            total=1,
            returned=1,
            truncated=False,
            items=[_filter(one, detail=True)],
        )
    listed = read_rows(await read(context, instance, "filters"), KIND, instance, "id", "name")
    # The indexers' names first, so that every text of the call has them masked where a setting
    # hides them.
    # autobrr answers every filter in one request, by name, and has no way to start later
    # (``getFilters`` in internal/http/filter.go reads only ``sort`` and ``indexer``), so the page
    # is cut here from the whole list.
    page = listed[arguments.offset : arguments.offset + arguments.limit]
    declare(ValueKind.TRACKER_NAME, _indexer_names(page))
    projected = [_filter(i, detail=False) for i in page]
    return Filters(
        instance=instance,
        total=len(listed),
        returned=len(projected),
        truncated=arguments.offset + len(projected) < len(listed),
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


class ReleasesInput(OffsetInput):
    narrows = ("push_status",)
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


class Releases(ToolOutput):
    """A page of releases. ``total`` is the number of releases only where it is surely that
    (#579): autobrr's own count is 0 past the end and, with a push status, counts pushes."""

    counts_offset_rows = True
    items_field = "items"

    instance: str
    total: int | None = Field(
        description="How many releases there are, where that is sure; null where it is not: "
        "autobrr's count is 0 for a page past the end, and with push_status it counts pushes, "
        "not releases"
    )
    returned: int
    truncated: bool = Field(
        description="True if more releases follow this page; with push_status, also if the page "
        "is full and the next may be empty"
    )
    items: list[Release]

    def text(self) -> str:
        shown = f"{self.returned} of {self.total}" if self.total is not None else f"{self.returned}"
        lines = [f"{KIND} {self.instance}: {shown} releases"]
        if self.total is None:
            lines[0] += " (total not known)"
        for r in self.items:
            pushes = ", ".join(f"{p.action} {p.status}" for p in r.pushes)
            lines.append(f"{r.time} {r.name} [{r.indexer}] {r.filter_status} {pushes}".rstrip())
        return "\n".join(lines)


def _push(item: Mapping[str, Any], release_name: object = None) -> Push:
    return Push(
        action=text(KIND, "action.name", item.get("action")),
        type=word(item.get("type")),
        client=text(KIND, "client.name", item.get("client")),
        status=word(item.get("status")),
        rejections=_errors("push.rejection", item.get("rejections"), None, release_name),
        time=_time(item.get("timestamp")),
    )


async def releases(context: ToolContext, arguments: ReleasesInput) -> Releases:
    instance = choose_instance(context, KIND, arguments.instance)
    query: dict[str, int | str] = {"offset": arguments.offset, "limit": arguments.limit}
    if arguments.push_status is not None:
        query["push_status"] = _PUSH_STATUS[arguments.push_status]
    page = as_dict(await read(context, instance, "releases", query=query), KIND, instance)
    items = read_rows(
        page.get("data"), KIND, instance, "id", "name", "filter_status", "timestamp", "indexer"
    )
    count = whole(page.get("count"))
    # Read in a worker thread: a long rejection must not hold up the event loop (#134).
    projected = await anyio.to_thread.run_sync(_releases, items[: arguments.limit])
    end = arguments.offset + len(projected)
    # autobrr's ``count`` is 0 for a page past the end, and with a push status it counts the
    # pushes (``COUNT(*)`` over the join, ``findReleases``), while its page is of distinct
    # releases (``SELECT DISTINCT r.id ... LIMIT``): so the count is the number of releases only
    # for a page with some, without a push status. A page short of ``limit`` ends the list.
    full = len(projected) >= arguments.limit
    total: int | None
    if arguments.push_status is None and projected and count is not None:
        total = max(count if count is not None else 0, end)
    elif (projected and not full) or (not projected and arguments.offset == 0):
        total = end
    else:
        total = None
    maybe_more = (arguments.push_status is not None or count is None) and full
    return Releases(
        instance=instance,
        total=total,
        returned=len(projected),
        truncated=(total > end) if total is not None else maybe_more,
        items=projected,
    )


def _releases(items: list[dict[str, Any]]) -> list[Release]:
    # The indexers' names first, so that every text of the call has them masked where a setting
    # hides them.
    declare(
        ValueKind.TRACKER_NAME,
        (i.get("name") for item in items if isinstance(i := item.get("indexer"), dict)),
    )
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
                rejections=_errors(
                    "release.rejection", item.get("rejections"), None, item.get("name")
                ),
                protocol=word(item.get("protocol")),
                size=whole(item.get("size")),
                pushes=[
                    _push(p, item.get("name"))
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
            "each action push and its status. `offset` reads further back: a release that arrives "
            "meanwhile shifts the rest, so one may come twice. Never a download or info URL."
        ),
        service=KIND,
        input_model=ReleasesInput,
        output_model=Releases,
        run=releases,
        requests=("releases",),
    ),
)

AUTOBRR: Final = ServiceKind(
    values=frozenset(
        {
            ValueKind.ADDRESS,
            ValueKind.EMAIL,
            ValueKind.USER_NAME,
            ValueKind.IRC_NICK,
            ValueKind.TRACKER_NAME,
        }
    ),
    schema=SCHEMA,
    request_list=REQUESTS,
    probe=probe,
    probe_requests=("config",),
    headers=headers,
    tools=TOOLS,
)
