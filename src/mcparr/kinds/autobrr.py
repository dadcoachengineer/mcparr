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
    as_dict,
    as_list,
    choose_instance,
    flag,
    get_json,
    number,
    read,
    text,
    when,
    whole,
    word,
)
from mcparr.kinds.servarr import NoOptions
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
    REDACTED_HOST,
    TRUNCATED,
    _last_step,
    current_held,
    mark_room,
    redact,
)
from mcparr.safety.redact import marked as marked_passes
from mcparr.safety.shown import current_setting, declare, declared_names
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
# The dotted run of name characters that starts at a host-name match: the whole name it is part of.
_RUN: Final = re.compile(r"[A-Za-z0-9-]++(?:\.[A-Za-z0-9-]++)*+")
_SUBTITLE_EXTENSIONS: Final = frozenset({"srt", "ass", "ssa", "vtt", "idx", "sup", "smi"})
# The extensions of a media, subtitle, archive or torrent file. Not ``.zip``, ``.mov``, ``.ts`` or
# ``.sub``: a host name may end in one, so such a name has no way to prove it is not a host.
_FILE_EXTENSIONS: Final = _SUBTITLE_EXTENSIONS | {
    *("mkv", "mp4", "m4v", "avi", "wmv", "mpg", "mpeg", "flv", "webm", "ogm", "ogv", "vob"),
    *("divx", "m2ts", "flac", "aac", "ogg", "opus", "m4a", "m4b", "wav", "wma", "ape", "mp3"),
    *("rar", "tar", "tgz", "7z", "bz2", "iso", "torrent"),
}
# What a release's name has that no host name and no key has (#384). A name is shown only if one of
# these stands in it as a label of its own, after at least one other label. Strong signs: a
# resolution (``1080p``), an episode (``S01E02``) or a known source or codec. A year (``2023``)
# alone is not enough to show the label before it.
_RESOLUTION: Final = re.compile(r"[0-9]{3,4}[pi]|4k|8k", re.IGNORECASE)
_EPISODE: Final = re.compile(r"s[0-9]{1,3}(?:e[0-9]{1,4})*|[0-9]{1,2}x[0-9]{2,3}", re.IGNORECASE)
_YEAR: Final = re.compile(r"(?:19|20)[0-9]{2}")
_STRONG_WORDS: Final = frozenset(
    {
        *("bluray", "bdrip", "brrip", "webrip", "web", "hdtv", "pdtv", "dvdrip", "dvd", "remux"),
        *("hdrip", "bd", "uhd", "x264", "x265", "h264", "h265", "hevc", "avc", "xvid", "divx"),
        *("vc1", "av1", "mpeg2"),
    }
)
# Labels that may follow the first sign: more of the same, and the usual tags of a release. Not a
# word that a host name could end in; a language code only in a subtitle's name, and not one that is
# a country's domain (``fr``, ``de``).
_TAG_WORDS: Final = _STRONG_WORDS | {
    *("hdr", "hdr10", "dv", "sdr", "proper", "repack", "internal", "extended", "uncut"),
    *("unrated", "remastered", "theatrical", "imax", "limited", "multi", "dual", "dubbed"),
    *("subbed", "complete", "atmos", "truehd", "dts", "aac", "ac3", "eac3", "ddp", "dd"),
    *("flac", "opus", "lpcm", "h", "x", "forced", "sdh", "dl", "hdr10", "rerip", "real"),
    # Streaming services, the languages of a release, and its other usual tags.
    *("amzn", "hulu", "dsnp", "atvp", "hmax", "max", "pcok", "dcu", "stan", "crav"),
    *("german", "french", "italian", "spanish", "english", "dutch", "russian", "swedish"),
    *("japanese", "korean", "chinese", "hindi", "nordic", "polish", "danish", "norwegian"),
    *("readnfo", "3d", "hsbs", "hybrid", "retail", "criterion", "colorized", "cut", "directors"),
    *("edition", "special", "collectors", "ultimate", "final", "uncensored", "anniversary"),
    *("restored", "batch", "funi", "adn", "hidive", "sample", "hdcam", "hdts", "hra"),
    *("telesync", "screener", "dvdscr", "webscr"),
}
_EXACT: Final = frozenset({"NF", "iT", "CR"})
_AUDIO: Final = re.compile(
    r"(?:ddp?|aac|e?ac|dts|flac|opus|lpcm|mp)[0-9]{1,3}|[0-9]{1,2}bit", re.IGNORECASE
)
_LANGUAGES: Final = frozenset(
    {
        *("en", "zh", "ja", "ko", "eng", "fre", "fra", "ger", "deu", "spa", "ita", "por", "dut"),
        *("rus", "jpn", "kor", "chi"),
    }
)
# A label of a title, as one has them: a word (``Matrix``, ``THE``, ``of``), digits (``1917``), or
# a word with one or two digits at its end (``Apollo13``), alone or joined by hyphens.
# Not a mix of cases or of letters and digits inside, as a key has.
_TITLE_PART: Final = r"(?:[A-Za-z][a-z']*|[A-Z]{2,}|[0-9]{1,4}|[A-Za-z][a-z]*[0-9]{1,2})"
_TITLE_WORD: Final = re.compile(rf"{_TITLE_PART}(?:-{_TITLE_PART}){{0,3}}")
# A label that ends the address a site puts before a name (``www.example.org.Some.Movie...``).
_ADDRESS_ENDS: Final = frozenset(
    {
        *("www", "com", "net", "org", "to", "me", "cc", "info", "io", "tv", "co", "biz", "xyz"),
        *("club", "vip", "pro", "top", "site", "online", "app", "dev", "us", "uk", "ru", "de"),
    }
)
# The group a tag may end in (``H264-NTb``, ``WEB-DL``): letters, and at most two digits at the end.
_GROUP: Final = re.compile(r"[A-Za-z]{1,20}(?:-[A-Za-z]{1,20})*[0-9]{0,2}")


def _tag(label: str) -> str:
    """The part of ``label`` before its first hyphen, in lower case; none of it is returned if the
    rest of the label is not a release group's name."""
    head, hyphen, group = label.partition("-")
    if hyphen and not _GROUP.fullmatch(group):
        return ""
    return head.lower()


def _strong(label: str) -> bool:
    shown = _tag(label)
    return bool(shown in _STRONG_WORDS or _RESOLUTION.fullmatch(shown) or _EPISODE.fullmatch(shown))


def _tail(label: str, before: str, subtitle: bool, extension: str) -> bool:
    """Whether ``label``, after the first sign and after the label ``before``, is one a release
    has: a sign, a tag, digits (``5.1``, ``264``), an audio format (``DDP5``), a year, and in a
    subtitle's name a language code after a label with a digit in it (``S01E02.en``)."""
    shown = _tag(label)
    if not shown:
        return False
    # Two-letter tags that are also a country's domain: only as written, ``NF``, ``iT`` and ``MA``
    # (after ``DTS-HD``).
    if label in _EXACT or (label == "MA" and before.lower().startswith("dts")):
        return True
    # ``Blu-ray`` is a tag as written in any case: its first part, ``blu``, is no tag of its own.
    if label.lower() == "blu-ray":
        return True
    if (
        shown in _TAG_WORDS
        or shown.isdigit()
        or _AUDIO.fullmatch(shown)
        or _strong(label)
        or _YEAR.fullmatch(shown)
    ):
        return True
    if extension == "torrent" and shown in _FILE_EXTENSIONS:
        return True
    return (
        subtitle
        and shown in _LANGUAGES
        and (any(c.isdigit() for c in before) or before.lower() in ("forced", "sdh"))
    )


def release(name: str) -> str | None:
    """What of ``name``, a dotted run of letters, digits and hyphens that the host-name pass
    matched, may be shown, or None if all of it is hidden. A name is shown only if it proves to be
    a release or an episode: it ends in a file extension, a label of it after the first is a sign
    (see ``_strong``) or a year, every label after the first sign is one a release has
    (``_tail``), nothing in it carries a held value's mark, and each label before the first sign is
    a word as a title has them. A site may put its address before a name: everything up to and
    with the last label there that is ``www`` or the end of an address is hidden as one marker. A
    host name glued to a title by a dot, with none of those, can't be told from the title."""
    *labels, extension = name.split(".")
    extension = extension.lower()
    if extension not in _FILE_EXTENSIONS or HELD_MARK in name.lower() or len(labels) < 2:
        return None
    first = next(
        (i for i, label in enumerate(labels) if i and (_strong(label) or _YEAR.fullmatch(label))),
        None,
    )
    if first is None or not all(_TITLE_WORD.fullmatch(x) for x in labels[:first]):
        return None
    subtitle = extension in _SUBTITLE_EXTENSIONS
    # After an episode, the episode's title may stand before the next sign.
    titled = _EPISODE.fullmatch(_tag(labels[first])) is not None
    for index in range(first + 1, len(labels)):
        label = labels[index]
        if titled and _TITLE_WORD.fullmatch(label):
            continue
        if not _tail(label, labels[index - 1], subtitle, extension):
            return None
        titled = _EPISODE.fullmatch(_tag(label)) is not None
    ends = [i for i, label in enumerate(labels[:first]) if label.lower() in _ADDRESS_ENDS]
    if not ends:
        return name
    hidden = ".".join(labels[: ends[-1] + 1])
    return REDACTED_HOST + name[len(hidden) :]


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
    rf"|(?:{_HOST_LABEL})++(?={HELD_MARK}))"
)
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
        return redact(_host_names(_HOST, marked_text, names))
    with marked_passes():
        return redact(_host_names(_HOST_MARKED, marked_text, names))


def _name_spans(text_: str, names: tuple[str, ...]) -> list[tuple[int, int]]:
    """Where each of ``names`` stands in ``text_``, as written, one after the other."""
    spans: list[tuple[int, int]] = []
    for name in names:
        at = text_.find(name)
        while at != -1:
            spans.append((at, at + len(name)))
            at = text_.find(name, at + len(name))
    return sorted(spans)


# The signs a release's name has inside it, where a dotted run ends (``DD+5.1``, ``Show&Tell``):
# the run goes on as the name does, so it is not a host name from end to end.
_NAME_SIGNS: Final = frozenset("+&'!~,[(")


def _in_a_name(
    spans: list[tuple[int, int]], starts: list[int], text_: str, start: int, end: int
) -> tuple[bool, bool]:
    """Whether ``start:end`` lies inside one of the ``spans``, which are sorted by ``starts``, and
    if so whether it may be a host name from end to end: not where the name goes on after it with
    one of ``_NAME_SIGNS``."""
    at = bisect.bisect_right(starts, start) - 1
    if at < 0 or spans[at][1] < end:
        return False, False
    return True, not (spans[at][1] > end and text_[end] in _NAME_SIGNS)


def _known_name(pattern: re.Pattern[str], run: str, judged: bool) -> str | None:
    """What of ``run``, a dotted run inside the release's own name, shows, or None to read it as
    any other run: all of it, but where it is a host name from end to end (``bnc.example.net``
    in a name of words) or starts with ``www.``, which are hidden as they are elsewhere. A run
    that goes on after what looks like a host (``Some.Movie.2023.1080p.x264-GRP``, where the
    pass matched ``Some.Movie``) is the name's own."""
    if judged and pattern.fullmatch(run) is not None:
        return None
    shown = release(run)
    if shown is not None:
        return shown
    return REDACTED_HOST if run.lower().startswith("www.") else run


def _host_names(pattern: re.Pattern[str], text_: str, names: tuple[str, ...] = ()) -> str:
    """``text_`` with each host name masked, but a release's name as ``release`` gives it, and
    the whole of ``names``, each of them the name of the release the text is about, which the same
    answer shows in its ``name`` field (#443): a dotted run that lies inside one, as it stands in
    the text with nothing taken out of it, is shown (a host name, a held value or a key beside or
    inside one has made the run longer or is a marker, so the run is not inside the name).
    Where the setting shows addresses, a name is left as it is unless it is a run with a value taken
    out in it or beside it: that one is part of the value, and stays hidden."""
    shows = bool(current_setting().address)
    pieces: list[str] = []
    done = 0
    spans = _name_spans(text_, names)
    starts = [span[0] for span in spans]
    for found in pattern.finditer(text_):
        if found.start() < done:
            continue
        run = _RUN.match(text_, found.start())
        shown: str | None = None
        if run is not None:
            inside, judged = (
                _in_a_name(spans, starts, text_, run.start(), run.end())
                if spans
                else (False, False)
            )
            if inside:
                shown = _known_name(pattern, run.group(), judged)
            if shown is None:
                shown = release(run.group())
        if run is not None and shown is not None:
            pieces += (text_[done : found.start()], shown)
            done = run.end()
            continue
        around = text_[max(0, found.start() - len(HELD_MARK)) : found.end() + len(HELD_MARK)]
        kept = shows and HELD_MARK not in around
        pieces += (text_[done : found.start()], found.group() if kept else REDACTED_HOST)
        done = found.end()
    pieces.append(text_[done:])
    return "".join(pieces)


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
    listed = [
        item
        for item in as_list(await read(context, instance, "irc"), KIND, instance)
        if isinstance(item, dict)
    ]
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
        one = as_dict(
            await read(context, instance, "filter", path={"id": arguments.id}), KIND, instance
        )
        declare(ValueKind.TRACKER_NAME, _indexer_names([one]))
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
    # The indexers' names first, so that every text of the call has them masked where a setting
    # hides them.
    declare(ValueKind.TRACKER_NAME, _indexer_names(listed[: arguments.limit]))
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
    query: dict[str, int | str] = {"limit": arguments.limit}
    if arguments.push_status is not None:
        query["push_status"] = _PUSH_STATUS[arguments.push_status]
    page = as_dict(await read(context, instance, "releases", query=query), KIND, instance)
    items = [i for i in as_list(page.get("data"), KIND, instance) if isinstance(i, dict)]
    count = whole(page.get("count"))
    total = max(count if count is not None else 0, len(items))
    # Read in a worker thread: a long rejection must not hold up the event loop (#134).
    projected = await anyio.to_thread.run_sync(_releases, items[: arguments.limit])
    return Releases(
        instance=instance,
        total=total,
        returned=len(projected),
        truncated=total > len(projected),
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
