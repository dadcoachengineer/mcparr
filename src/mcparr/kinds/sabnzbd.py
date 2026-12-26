"""SABnzbd (issue #396): the queue, the history, speed and disk, the news servers and the warnings.

SABnzbd's API (``sabnzbd/api.py``, read 2026-12-24 at tags 3.7.2, 4.5.3 and 5.2.0) is one path,
``/api``, where the ``mode`` parameter picks the operation and, for some modes, ``name`` picks a
sub-operation: ``mode=queue&name=delete``, ``mode=history&name=delete``, ``mode=status&name=
unblock_server`` and ``mode=config&name=speedlimit`` all change something. There is **no key that
only reads**: the NZB key can add downloads and read nothing, and the API key does everything,
``get_config`` (which returns the NZB key, server hosts and user names) and ``shutdown`` included.
So the request list is the protection (PRD rule R1). Every rule is a ``POST /api`` whose form body
pins ``mode`` and ``output=json`` and takes no ``name``: no argument of any tool can add a field,
because the body holds only the pinned fields, the few free ones a rule names, and the key.

The key goes in the form body (``apikey``), which SABnzbd reads from a POST (``interface.py``,
``request_params``): never in a URL, so never in an access log. The request list names it as
``auth_body`` and the client adds it, to the rules that say so and to no other; no tool code
handles it. ``mode=version`` needs no key and is sent without one.

The reads, each a report of the app's state:

- ``mode=version``, then ``mode=queue`` with ``limit=1`` (the status check: ``version`` takes no
  key, so the second read is what tests it);
- ``mode=queue`` with ``start``, ``limit`` and ``cat``: the jobs, in the queue's order;
- ``mode=history`` with ``start``, ``limit``, ``cat`` and ``failed_only``: finished jobs, newest
  first, never the archive (``archive`` is not on the list);
- ``mode=server_stats``: bytes and article counts for each news server;
- ``mode=fullstatus`` with ``skip_dashboard=1`` pinned: each server's connections. Without it
  SABnzbd looks up its public address at an outside host (``getipaddress.py``), and
  ``calculate_performance`` runs disk and speed tests, which no rule can send;
- ``mode=warnings`` (no ``name``: ``name=clear`` empties the list) and ``mode=get_cats``.

Never on the list: ``addurl``, ``addfile``, ``addlocalfile``, ``retry``, ``pause``, ``resume``,
``shutdown``, ``restart``, ``get_config``, ``set_config``, ``del_config``, ``showlog``,
``scriptlog``, ``browse``, ``nzbsearch`` (which calls an indexer), ``config`` and every ``name``.

Never returned: a job's ``password``, ``script``, ``unpackopts`` and ``labels`` the app did not
write; a history job's ``url`` (an indexer link with its key), ``url_info``, ``nzb_name``,
``path``, ``storage``, ``script_line``, ``stage_log`` and ``password``; ``fullstatus``'s server
address, canonical name, article and file names, folders, log paths, addresses and
``serversslinfo``; the warnings' ``origin`` (a source file and line).

A failed job fetched from a link has the whole link in its name, as ``<name> - <link>`` or the link
alone (``urlgrabber.py``, ``fail_to_history``), and while it is fetched the queue's name is
``Trying to fetch NZB from <link>``. A name is cut at the first ``scheme://``, and the cut piece
and the history's ``url`` are read by the shared URL reader and declared, so that each of their
values (the key, the host, a passkey in the path) is masked in every other text of the call. A
``{{password}}`` in a name is cut and declared as a credential. Free text goes through the shared
masker (:mod:`mcparr.safety.masker`, #333). The news servers' names are often the provider's host:
each is declared as an address, so it is masked wherever it stands, and each server also has a
number.
"""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable, Iterable, Mapping
from datetime import UTC, datetime
from typing import Any, Final, Literal

import anyio
from pydantic import Field

from mcparr import download_code
from mcparr.config import KindSchema
from mcparr.kinds import standing as words
from mcparr.kinds.base import Probe, ServiceKind, clean_version
from mcparr.kinds.common import (
    DownloadInput,
    InstanceInput,
    PagedInput,
    as_list,
    check_cancelled,
    choose_instance,
    get_json,
    marked,
    masking,
    redacted,
    text,
    unexpected,
    whole,
    word,
)
from mcparr.kinds.servarr import schema
from mcparr.kinds.torrents import (
    MAX_CHARS,
    MAX_DEAR,
    MAX_DECLARED,
    MAX_NAME,
    MAX_ORDINARY,
    MAX_SCAN,
    MAX_VALUE,
)
from mcparr.masking_policy import ValueKind
from mcparr.outbound.client import ServiceClient, ServiceError
from mcparr.outbound.rules import BodyKind, RequestList, RequestRule
from mcparr.safety import masker
from mcparr.safety.redact import REDACTED_HOST, current_held
from mcparr.safety.release_names import HOST_NAME, NAME_RUN, is_release_name
from mcparr.safety.shown import current_setting
from mcparr.safety.urls import Budget, OverBudget, host_literals, url_literals
from mcparr.tools.registry import (
    AppError,
    Refused,
    TooLarge,
    ToolContext,
    ToolError,
    ToolItem,
    ToolOutput,
    ToolSpec,
    UnexpectedAnswer,
)

KIND: Final = "sabnzbd"

SCHEMA: Final[KindSchema] = schema(KIND)

# 2000-01-01 to 2100-01-01: a Unix time outside these is not a real time.
_EARLIEST: Final = 946684800
_LATEST: Final = 4102444800
_MIB: Final = 1024**2
_GIB: Final = 1024**3


def _rule(
    name: str,
    mode: str,
    *,
    free: tuple[str, ...] = (),
    fixed: Mapping[str, str] | None = None,
    key: bool = True,
) -> RequestRule:
    """One read: ``POST /api`` with ``mode`` and ``output=json`` pinned, and no ``name``."""
    return RequestRule(
        name,
        "POST",
        "/api",
        body=BodyKind.FORM,
        fixed_body={"mode": mode, "output": "json", **(fixed or {})},
        free_body=frozenset(free),
        auth_body=key,
    )


REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        _rule("version", "version", key=False),
        _rule("queue", "queue", free=("start", "limit", "cat")),
        _rule("history", "history", free=("start", "limit", "cat", "failed_only")),
        _rule("server_stats", "server_stats"),
        # skip_dashboard=1 stops the public-address lookup at an outside host; "1" because
        # SABnzbd reads the flag with int(): "true" is false.
        _rule("fullstatus", "fullstatus", fixed={"skip_dashboard": "1"}),
        _rule("warnings", "warnings"),
        _rule("categories", "get_cats"),
    ),
    auth_body=frozenset({"apikey"}),
)


def body_credentials(credentials: Mapping[str, str]) -> Mapping[str, str]:
    return {"apikey": credentials["api_key"]}


# --- reading an answer ------------------------------------------------------------------------


def _error_for(instance: str, error: object) -> ToolError:
    """The error of an answer with ``status: false``: SABnzbd's own two key messages are told
    apart by their fixed text, which is compared and never shown (its other texts name things a
    request held)."""
    said = error.casefold() if isinstance(error, str) else ""
    if said in {"api key incorrect", "api key required"}:
        return Refused(f"{KIND} instance {instance!r}: {_KEY_REFUSED}")
    return AppError(f"{KIND} instance {instance!r}: SABnzbd answered with an error")


def _answer(data: Any, instance: str) -> dict[str, Any]:
    """The JSON object of an answer. HTTP 200 with ``status: false`` is an error."""
    if not isinstance(data, dict):
        raise UnexpectedAnswer(
            f"{KIND} instance {instance!r}: the answer is not in the expected shape"
        )
    if data.get("status") is False:
        raise _error_for(instance, data.get("error"))
    return data


_KEY_REFUSED: Final = (
    "the API key was refused. Use the API key of Config, General: the NZB key can read nothing"
)


_KEY_OR_HOST: Final = (
    "the key was refused, or SABnzbd doesn't accept this host name (host_whitelist). Use the "
    "API key of Config, General: the NZB key can read nothing"
)


async def _post(
    client: ServiceClient, rule: str, instance: str, body: Mapping[str, str | int] | None = None
) -> dict[str, Any]:
    """Send one read. SABnzbd 5.x answers a missing, wrong or NZB key with HTTP 403 and plain
    text; older releases answered 200 with ``status: false`` (:func:`_answer`)."""
    try:
        data = await get_json(client, rule, body=body)
    except ServiceError as error:
        if error.status == 403:
            # The key check and the host check (``host_whitelist``) both answer 403, and the
            # answer's text is not read here: it is not said which one it was.
            raise Refused(f"{KIND} instance {instance!r}: {_KEY_OR_HOST}") from None
        if error.status == 401:
            raise Refused(f"{KIND} instance {instance!r}: {_KEY_REFUSED}") from None
        raise
    return _answer(data, instance)


async def _section(
    client: ServiceClient,
    rule: str,
    instance: str,
    key: str,
    body: Mapping[str, str | int] | None = None,
) -> dict[str, Any]:
    """``answer[key]`` of a read, which must be an object (``history`` is ``false`` where the
    app thinks the caller already has it, which no request of MCParr's says)."""
    data = await _post(client, rule, instance, body)
    section = data.get(key)
    if not isinstance(section, dict):
        raise UnexpectedAnswer(
            f"{KIND} instance {instance!r}: the answer is not in the expected shape"
        )
    return section


# --- reading a number SABnzbd writes as text ------------------------------------------------------

_DECIMAL: Final = re.compile(r"[0-9]{1,15}(?:\.[0-9]{1,6})?")
_SIZE: Final = re.compile(r"\s*([0-9]{1,15}(?:\.[0-9]{1,6})?)\s*([KMGTP]?)B?\s*")
_UNITS: Final = {"": 1, "K": 1024, "M": 1024**2, "G": 1024**3, "T": 1024**4, "P": 1024**5}
_CLOCK: Final = re.compile(r"[0-9]{1,6}(?::[0-9]{1,2}){1,3}")
_COUNT: Final = re.compile(r"[0-9]{1,15}")


def _decimal(value: object) -> float | None:
    """A decimal as a number or as the text ``"%.2f"`` makes ("1234.56")."""
    if isinstance(value, str) and _DECIMAL.fullmatch(value):
        return float(value)
    if isinstance(value, int | float) and not isinstance(value, bool):
        found = float(value)
        return found if math.isfinite(found) and found >= 0 else None
    return None


def _scaled(value: object, factor: int) -> int | None:
    found = _decimal(value)
    return None if found is None else round(found * factor)


def _size(value: object) -> int | None:
    """Bytes from SABnzbd's ``to_units`` text ("512 B", "1.2 GB", "100 G"); a bare number is
    bytes."""
    if isinstance(value, int | float) and not isinstance(value, bool):
        return _scaled(value, 1)
    if not isinstance(value, str):
        return None
    found = _SIZE.fullmatch(value)
    if found is None:
        return None
    return round(float(found.group(1)) * _UNITS[found.group(2)])


def _quota_left(value: object) -> int | None:
    """What is left of a quota. SABnzbd takes the bytes off before it checks, so a spent quota
    ends just below zero ("-3.4 MB"): that is 0 left."""
    if isinstance(value, str) and value.lstrip().startswith("-"):
        left = _size(value.lstrip()[1:])
        return None if left is None else 0
    return _size(value)


def _clock(value: object) -> int | None:
    """Seconds of ``H:MM:SS``, ``MM:SS`` or, past a day, ``D:HH:MM:SS`` (``calc_timeleft``,
    ``pause_int``)."""
    if not isinstance(value, str) or not _CLOCK.fullmatch(value):
        return None
    parts = [int(p) for p in value.split(":")]
    if len(parts) == 4:
        days, hours, minutes, seconds = parts
        return ((days * 24 + hours) * 60 + minutes) * 60 + seconds
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + part
    return seconds


def _count(value: object) -> int | None:
    """A whole number, or the text of one (``have_warnings`` is "3")."""
    if isinstance(value, str) and _COUNT.fullmatch(value):
        return int(value)
    return whole(value) if isinstance(value, int) and value >= 0 else None


def _time(value: object) -> str | None:
    """A Unix time as ISO 8601 in UTC, or None."""
    seconds = whole(value)
    if seconds is None or not _EARLIEST <= seconds <= _LATEST:
        return None
    return datetime.fromtimestamp(seconds, tz=UTC).isoformat().replace("+00:00", "Z")


def _seconds(value: object) -> int | None:
    found = whole(value)
    return found if found is not None and 0 <= found <= 10**9 else None


# --- what one call declares and masks --------------------------------------------------

POOL: Final = anyio.CapacityLimiter(2)  # the threads that declare and mask (#352)
DEADLINE: Final = 10.0  # seconds one call works at declaring and masking
_NOT_CHEAP: Final = re.compile(r"[^A-Za-z0-9._-]")
_DEAR: Final = re.compile(r"[^\x20-\x7e]|[\"'<>&]")
_URL_START: Final = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]{1,15}://")
_BRACES: Final = re.compile(r"\{\{")
_PASSWORD_WORD: Final = re.compile(r"\spassword=", re.IGNORECASE)
_TRAILING: Final = re.compile(r"[\s\-:|]+\Z")

_OVER: Final = (
    "Every name and message in this answer is hidden: it holds more than MCParr can mask in one "
    "call (over {cap} sensitive values, values or names too long or too costly to read, or "
    "more than {seconds} seconds of work), and a text masked with only some of them could show "
    "the rest. A smaller limit or a category may avoid this."
)


class _Late(Exception):
    """The call's time is up."""


def _check(deadline: float) -> None:
    check_cancelled()
    if time.monotonic() > deadline:
        raise _Late


class _Values:
    """The sensitive values one call declares, with the limits that keep masking bounded (the
    torrent clients' own, :mod:`mcparr.kinds.torrents`). ``over`` is true once any is passed: no
    text can then be masked with all its values, so none is shown."""

    def __init__(self) -> None:
        self.found: set[masker.Literal] = set()
        self.budget = Budget(MAX_SCAN)
        self.over = False
        self._chars = MAX_CHARS
        self._ordinary = MAX_ORDINARY
        self._dear = MAX_DEAR

    def add(self, literals: Iterable[masker.Literal]) -> None:
        for literal in literals:
            if literal in self.found:
                continue
            value = literal.value
            if len(value) > MAX_VALUE:
                self.over = True
                return
            self.found.add(literal)
            self._chars -= len(value)
            if not (value.isascii() and value.isalnum()):
                not_cheap = _NOT_CHEAP.subn("", value)[1]
                very = _DEAR.subn("", value)[1]
                self._dear -= very
                self._ordinary -= not_cheap - very
            if len(self.found) > MAX_DECLARED or min(self._chars, self._ordinary, self._dear) < 0:
                self.over = True
                return

    def url(self, link: str) -> None:
        """What a link holds: its key, user, host and passkeys, each as it is written."""
        try:
            self.add(url_literals(link, passkeys=True, users=True, hosts=True, budget=self.budget))
        except OverBudget:
            self.over = True

    def messages(self, *values: object) -> None:
        """The links in messages of the app, declared as any link is, and the host and the
        canonical name of a news server in the sentences that give them (:data:`_HOST_SENTENCES`),
        which are neither the config keyword nor the display name."""
        for value in values:
            cut, links = unlink(value)
            for link in links:
                self.url(link)
            if isinstance(cut, str):
                for pattern in _HOST_SENTENCES:
                    for found in pattern.finditer(cut):
                        for host in found.groups():
                            self.hosts(host)

    def secret(self, value: object) -> None:
        if isinstance(value, str) and value.strip():
            self.add([masker.Literal(value.strip(), masker.Category.CREDENTIAL)])

    def hosts(self, name: object) -> None:
        """A news server's name, hidden whole: the name of a news server is the person's own
        text (``servername`` is a display name and the ``server_stats`` key is a config keyword,
        and either can be a host), so it is declared as it is, and as an address where it names
        a machine."""
        if isinstance(name, str) and name.strip():
            self.add(host_literals(name))
            if len(name.strip()) >= _MIN_NAME:
                self.add([masker.Literal(name.strip(), masker.Category.ADDRESS)])
            # SABnzbd's own keyword for a server is ``host:port`` (``init_server``), and its
            # sentences write the host alone: the host part is declared too, even of one word.
            kept = _KEYWORD_PORT.fullmatch(name.strip())
            if kept is not None and len(kept.group(1)) >= _MIN_NAME:
                self.add(host_literals(kept.group(1)))
                self.add([masker.Literal(kept.group(1), masker.Category.ADDRESS)])

    def address(self, value: object) -> None:
        if isinstance(value, str) and value.strip():
            self.add([masker.Literal(value.strip(), masker.Category.ADDRESS)])

    def declared(self) -> masker.Declared | None:
        if self.over:
            return None
        return masker.Declared(tuple(sorted(self.found, key=lambda lit: (lit.value, lit.category))))


def split_name(name: str) -> tuple[str, list[str], list[str]]:
    """A job name as SABnzbd shows it, cut to what is the name: the name, the link pieces and the
    passwords that were cut.

    A link is cut with everything after it (``<name> - <link>``, ``Trying to fetch NZB from
    <link>`` and a link alone are all SABnzbd writes), and so are ``{{password}}`` and
    `` password=...``, where SABnzbd takes a password from a name (``scan_password``)."""
    links: list[str] = []
    passwords: list[str] = []
    start = _URL_START.search(name)
    if start is not None:
        links.append(name[start.start() :])
        name = name[: start.start()]
    while (opening := _BRACES.search(name)) is not None:
        # SABnzbd reads up to the last ``}}`` (``scan_password``): ``{{ab}}cd}}`` is one password.
        closing = name.rfind("}}", opening.end())
        inner = name[opening.end() : closing if closing >= 0 else len(name)]
        passwords.append(inner.strip())
        name = name[: opening.start()] + (name[closing + 2 :] if closing >= 0 else "")
    word_at = _PASSWORD_WORD.search(name)
    if word_at is not None:
        passwords.append(name[word_at.end() :].strip())
        name = name[: word_at.start()]
    return _TRAILING.sub("", name).strip(), links, [p for p in passwords if p]


def _field(
    field: str,
    value: object,
    declared: masker.Declared | None,
    *,
    max_length: int = 300,
    then: Callable[[str], str] | None = None,
) -> str | None:
    """A text of the app: masked with what the call declared, or the marker alone where it could
    not be declared."""
    if declared is None:
        return redacted(KIND, field, value, max_length=max_length)
    return text(KIND, field, value, max_length=max_length, declared=declared, then=then)


_PORT_AFTER: Final = re.compile(r":[0-9]{1,5}(?![0-9A-Za-z])")


def _a_known_name(run: re.Match[str], known: frozenset[str]) -> bool:
    """Whether ``run`` is the name of a job the call has read. Not a word that is a host name
    from end to end: a job named so is no proof it is not a host."""
    word = run.group()
    return word in known and HOST_NAME.fullmatch(word) is None


def _hide_hosts(
    *, keep_releases: bool, known: frozenset[str] = frozenset()
) -> Callable[[str], str]:
    """The pass of a text that may hold a news server's host in a sentence in any language: each
    word in the form of a host name (labels joined by dots, the last of letters), with or without
    a port, in brackets, quotes or parentheses, is masked. With ``keep_releases``, a word that is a
    release's name (``is_release_name`` of ``mcparr.safety.release_names``) or one of ``known``
    (the names of the jobs the call has read) is not: warnings and failures name releases too.
    Where the operator shows addresses, nothing is."""

    def then(masked: str) -> str:
        if current_setting().address:
            return masked
        pieces: list[str] = []
        done = 0
        for found in HOST_NAME.finditer(masked):
            run = NAME_RUN.match(masked, found.start())
            if (
                keep_releases
                and run is not None
                and (_a_known_name(run, known) or is_release_name(run.group()))
            ):
                pieces.append(masked[done : run.end()])
                done = run.end()
                continue
            port = _PORT_AFTER.match(masked, found.end())
            pieces += (masked[done : found.start()], REDACTED_HOST)
            done = port.end() if port is not None else found.end()
        pieces.append(masked[done:])
        return "".join(pieces)

    return then


_LINK: Final = re.compile(r"[A-Za-z][A-Za-z0-9+.\-]{1,15}://[^\s\"'<>]*")
_MESSAGE_CHARS: Final = 2000
_TRACEBACK: Final = "Traceback (most recent call last)"
# The sentences of SABnzbd that hold a news server's host (``server.host``) or the canonical name
# of its address, read at 3.7.2, 4.5.3 and 5.2.0 (``downloader.py``, ``newswrapper.py``; the
# texts are in the language the person chose, and only the English ones are known):
#   Cannot connect to server H [why] | Too many connections to server H [why]
#   Failed login for server H [why] | Login from too many different IP addresses to server H [why]
#   Server H will be ignored for N minutes | Server H reported: text
#   Server H uses an untrusted certificate [why]
#   Failed to connect: why [N@]H:PORT (C)     (3.7.2 has no N@)
#   N@H: Received unknown status code N for article A
# A server's display name (``Server %s is expiring``, ``has used the specified quota``) is
# declared from ``fullstatus``.
_WORD: Final = r"([^\s\[\]()@]{1,255})"
_HOST_SENTENCES: Final = (
    re.compile(
        r"(?:[Cc]annot connect to server|[Tt]oo many connections to server|"
        r"[Ff]ailed login for server|different IP addresses to server) " + _WORD
    ),
    re.compile(
        r"\b[Ss]erver " + _WORD + r" (?:will be ignored|reported:|uses an untrusted certificate)"
    ),
    re.compile(
        r"Failed to connect: .{0,300}?\s(?:\d{1,6}@)?([^\s@()]{1,255}?):\d{1,5} "
        r"\(([^()\s]{0,255})\)"
    ),
    re.compile(r"\b\d{1,6}@([^\s@:]{1,255}): Received unknown status code"),
)
_MIN_NAME: Final = 3
_KEYWORD_PORT: Final = re.compile(r"([^:\s]{1,255}):[0-9]{1,5}")


def unlink(value: object) -> tuple[object, list[str]]:
    """A message of the app without the links in it, and the links: an indexer link in a failure
    or a warning holds the indexer's host and key, which the call declares, and none of it is
    left to read. Only the first 2,000 characters are read: what is shown is at most 500."""
    if not isinstance(value, str):
        return value, []
    value = value[:_MESSAGE_CHARS]
    if _TRACEBACK in value:
        # A traceback holds the paths of SABnzbd's own files and the person's: its first line stays.
        value = value.split("\n", 1)[0]
    if "://" not in value:
        return value, []
    return _LINK.sub("[link]", value), _LINK.findall(value)


# An id SABnzbd made is "SABnzbd_nzo_" and eight characters of a-z, 0-9 and "_" (``mkstemp`` in
# ``get_new_id``, read in 3.7.2, 4.5.3 and 5.2.0). Eight and no more: an "_word" right behind an id
# is not a part of it. A shorter run that nothing of the alphabet follows is read too.
_JOB_ID: Final = re.compile(
    r"SABnzbd_nzo_(?:[a-z0-9_]{8}|[a-z0-9_]{1,7}(?![a-z0-9_]))", re.IGNORECASE
)


# A GUID (``8-4-4-4-12`` hexadecimal digits): what a running SABnzbd 5 gives as a job's id, found in
# a message of its own that names a job this call did not read (a warning).
_GUID: Final = re.compile(
    r"(?<![0-9a-f-])[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}(?![0-9a-f-])",
    re.IGNORECASE,
)


class JobIds:
    """The ids (``nzo_id``) of the jobs a call read, to be hidden in everything it returns: in
    any case, wherever they stand in a text, whatever they look like (SABnzbd 5 gives a GUID,
    older ones ``SABnzbd_nzo_`` and eight characters)."""

    def __init__(self, items: Iterable[object]) -> None:
        found = {
            i.strip()
            for item in items
            if isinstance(item, dict) and isinstance(i := item.get("nzo_id"), str)
            if download_code.code(i) is not None
        }
        # The longest first, so that an id that holds another is read whole.
        ordered = sorted(found, key=lambda i: (-len(i), i))
        self._pattern = (
            re.compile("|".join(re.escape(i) for i in ordered), re.IGNORECASE) if ordered else None
        )

    def hide(self, text: str) -> str:
        if self._pattern is None:
            return text
        return self._pattern.sub(lambda m: download_code.code(m.group()) or "[id]", text)


def without_ids(value: object, ids: JobIds | None = None) -> object:
    """``value`` with a job's id (SABnzbd's ``nzo_id``) replaced by its download code, wherever it
    stands in a name or a message: the id is not returned, only the code. ``ids`` are those of the
    jobs the call read, which are found whatever they look like; any other is found by its shape
    (``SABnzbd_nzo_`` and the characters after it), which is read from the source and not seen on
    a running app. An id that has no code (shorter than 16 characters) is replaced by ``[id]``."""
    if not isinstance(value, str):
        return value
    hidden = ids.hide(value) if ids is not None else value
    return _JOB_ID.sub(lambda m: download_code.code(m.group()) or "[id]", hidden)


def _guids_hidden(value: str) -> str:
    """``value`` with each GUID in it as ``[id]``: no GUID in a message is of use to a person, and
    one is a job's id. The id of a job this call read is already its code (see :class:`JobIds`):
    any GUID left is of a job it did not read, and a code made of it would lead nowhere."""
    return _GUID.sub("[id]", value)


def _message(
    field: str,
    value: object,
    declared: masker.Declared | None,
    *,
    about_a_server: bool = False,
    known: frozenset[str] = frozenset(),
    ids: JobIds | None = None,
) -> str | None:
    """A message of the app (a failure, a warning, a server's complaint): no link in it, then
    masked with what the call declared, and every word in the form of a host name, whatever the
    language of the sentence (SABnzbd's texts are translated): all of them where the text is
    about one news server only, and all but a release's name where it may name releases."""
    return _field(
        field,
        _guids_hidden(str(without_ids(unlink(value)[0], ids))) if isinstance(value, str) else value,
        declared,
        max_length=500,
        then=_hide_hosts(keep_releases=not about_a_server, known=known),
    )


def _too_long(*values: object) -> bool:
    return any(isinstance(v, str) and len(v) > MAX_NAME for v in values)


# --- sabnzbd_queue ------------------------------------------------------------------------------


class OffsetInput(DownloadInput):
    pages_by = "offset"
    offset: int = Field(default=0, ge=0, le=1_000_000, description="Jobs to skip")


class QueueInput(OffsetInput):
    category: str | None = Field(
        default=None,
        min_length=1,
        max_length=100,
        pattern=r"^[^\x00-\x1f\x7f]+$",
        description="Only jobs in this category (a name from sabnzbd_categories)",
    )


# SABnzbd's own word for a job (``status``, in English whatever the interface's language) and the
# shared word for where it stands (:mod:`mcparr.kinds.standing`). ``Fetching`` is a job downloading
# extra par2 files (``constants.py``, 3.7.2 and 5.2.0), which is data coming in; ``Grabbing`` is
# getting the NZB from a site, and a job with a delay left (``Propagating``) is waiting. A word not
# here has no shared one.
STANDING: Final[dict[str, words.Standing]] = {
    "downloading": "downloading",
    "paused": "paused",
    "queued": "queued",
    "fetching": "downloading",
    "grabbing": "waiting",
    "propagating": "waiting",
    "checking": "checking",
    "quickcheck": "checking",
    "verifying": "checking",
    "repairing": "repairing",
    "extracting": "unpacking",
    "moving": "moving",
    "failed": "failed",
}


class QueueJob(ToolItem):
    download: str | None = Field(description=download_code.DESCRIPTION)
    name: str | None
    category: str | None
    state: str | None = Field(description="SABnzbd's own word for the job's status")
    standing: words.Standing | None = Field(description=words.STANDING_DESCRIPTION)
    priority: str | None
    size_bytes: int | None
    left_bytes: int | None
    progress_percent: int | None
    eta_seconds: int | None
    added: str | None
    labels: list[str]


class Queue(ToolOutput):
    """A page of SABnzbd's queue: ``total`` is the number of jobs the filter matches. ``note``
    says why every name is hidden, when the answer holds more than one call can mask."""

    counts_offset_rows = True
    items_field = "items"

    instance: str
    total: int | None
    returned: int
    truncated: bool
    items: list[QueueJob]
    not_moving_because: list[words.Why] = Field(description=words.WHY_DESCRIPTION)
    not_moving_unchecked: list[words.Why] = Field(description=words.UNCHECKED_DESCRIPTION)
    resumes_in_seconds: int | None = Field(description="Left of a timed pause, where there is one")
    note: str | None = None

    def text(self) -> str:
        of = f" of {self.total}" if self.total is not None else ""
        lines = [f"{KIND} {self.instance}: {self.returned}{of} queued jobs"]
        if (why := words.sentence(self.not_moving_because, self.not_moving_unchecked)) is not None:
            lines.append(why)
        if self.note is not None:
            lines.append(self.note)
        for job in self.items:
            progress = f"{job.progress_percent}%" if job.progress_percent is not None else "?"
            lines.append(f"{job.name} [{job.state}] {progress}")
        return "\n".join(lines)


def _slots(section: dict[str, Any], key: str = "slots") -> list[dict[str, Any]]:
    return [slot for slot in as_list_or_empty(section.get(key)) if isinstance(slot, dict)]


def as_list_or_empty(value: object) -> list[Any]:
    return value if isinstance(value, list) else []


def _category_asked(
    items: list[dict[str, Any]], key: str, asked: str | None, instance: str
) -> None:
    """A parameter an app does not know is ignored and the answer is the whole list: so an answer
    that holds a job of another category than the one asked for is refused."""
    if asked is None:
        return
    for item in items:
        got = item.get(key)
        if isinstance(got, str) and got.casefold() != asked.casefold():
            raise UnexpectedAnswer(
                f"{KIND} instance {instance!r}: the answer ignored the category that was asked for"
            )


def _queue_values(items: list[dict[str, Any]]) -> _Values:
    values = _Values()
    for item in items:
        values.secret(item.get("password"))
        name = item.get("filename")
        if isinstance(name, str) and len(name) <= MAX_NAME:
            _, links, passwords = split_name(name)
            for link in links:
                values.url(link)
            for password in passwords:
                values.secret(password)
    return values


def _job(item: dict[str, Any], declared: masker.Declared | None, ids: JobIds) -> QueueJob:
    raw = item.get("filename")
    name = split_name(raw)[0] if isinstance(raw, str) and len(raw) <= MAX_NAME else raw
    name = without_ids(name, ids)
    size = _scaled(item.get("mb"), _MIB)
    left = _scaled(item.get("mbleft"), _MIB)
    percent = _count(item.get("percentage"))
    eta = _clock(item.get("timeleft"))
    labels = item.get("labels")
    return QueueJob(
        download=download_code.code(item.get("nzo_id")),
        name=_field("job.name", name, declared) if name else None,
        category=_field("job.category", item.get("cat"), declared),
        state=word(item.get("status")),
        standing=words.from_state(item.get("status"), STANDING),
        priority=word(item.get("priority")),
        size_bytes=size if size is not None else _size(item.get("size")),
        left_bytes=left if left is not None else _size(item.get("sizeleft")),
        progress_percent=percent if percent is not None and percent <= 100 else None,
        # "0:00:00" is also what SABnzbd writes for a paused job or no speed: not a time left.
        eta_seconds=eta if eta else None,
        added=_time(item.get("time_added")),
        labels=[w for w in (word(x) for x in as_list_or_empty(labels)) if w is not None][:20],
    )


def _queue_project(items: list[dict[str, Any]], limit: int) -> tuple[list[QueueJob], str | None]:
    deadline = time.monotonic() + DEADLINE
    shown = items[:limit]
    ids = JobIds(items)
    declared: masker.Declared | None = None
    if not _too_long(*(i.get("filename") for i in shown), *(i.get("cat") for i in shown)):
        declared = _queue_values(items).declared()
    projected: list[QueueJob] = []
    if declared is not None:
        try:
            declared.masker(frozenset(), current_held())
            for item in shown:
                _check(deadline)
                projected.append(_job(item, declared, ids))
            _check(deadline)
        except _Late:
            declared = None
    if declared is None:
        projected = [_job(item, None, ids) for item in shown]
    return projected, None if declared is not None else _note()


def _note() -> str:
    return _OVER.format(cap=f"{MAX_DECLARED:,}", seconds=f"{DEADLINE:g}")


SCAN_PAGE: Final = 500
MAX_SCAN_JOBS: Final = 10_000


async def _with_download(
    client: ServiceClient,
    rule: str,
    instance: str,
    key: str,
    body: Mapping[str, str | int],
    wanted: str,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """The jobs of a list that have the download code ``wanted``, and the last page read (its
    head says whether SABnzbd is paused, and the rest). A code can't be turned back into
    a job id, so the list is read in its own order (a history is newest first), :data:`SCAN_PAGE`
    jobs at a time, and the search ends with the page that holds the job. A job not found within
    :data:`MAX_SCAN_JOBS` jobs is refused as too far back to look for, and not found."""
    start = 0
    while True:
        section = await _section(
            client, rule, instance, key, {**body, "start": start, "limit": SCAN_PAGE}
        )
        page = _slots(section)
        if found := [j for j in page if download_code.is_for(wanted, j.get("nzo_id"))]:
            return found, section
        total = _count(section.get("noofslots"))
        start += SCAN_PAGE
        if len(page) < SCAN_PAGE or (total is not None and start >= total):
            return [], section
        if start >= MAX_SCAN_JOBS:
            raise TooLarge(
                f"{KIND} instance {instance!r}: the download was not among the first "
                f"{MAX_SCAN_JOBS} jobs, which is as far as a search by a download code looks"
            )


def _not_moving(
    head: dict[str, Any], servers: list[dict[str, Any]] | None, servers_failed: bool = False
) -> tuple[list[words.Why], int | None, list[words.Why]]:
    """Why the whole queue does not move, from the queue's head (and ``servers``, ``fullstatus``'s
    list, read only where nothing else explains a queue that has jobs and no speed), each a fact
    SABnzbd states; the seconds left of a timed pause; and the reasons that could not be checked
    because the read of the servers failed. SABnzbd does not say whether a pause is the schedule's
    or a person's, so that is ``paused`` and no more. A queue with no job in it has no reason.
    ``serveractive`` is False only for a server SABnzbd has blocked (``Server.deactivate``, after
    a failure, until a timer ends), and is True for one with nothing to do; ``servererror`` is
    set at a failure and not cleared, so it says nothing about now and is never read."""
    reasons: list[words.Why] = []
    unchecked: list[words.Why] = ["no_news_server_on", "news_servers_blocked"]
    if (_count(head.get("noofslots")) or 0) == 0:
        return [], None, []
    paused = marked(head.get("paused"))
    timer = _timer(head.get("pause_int"))
    have_quota = marked(head.get("have_quota"))
    quota_spent = bool(have_quota) and _quota_left(head.get("left_quota")) == 0
    if paused:
        reasons.append("paused_for_a_time" if timer is not None else "paused")
    if quota_spent:
        reasons.append("quota_used_up")
    working = _count(head.get("noofslots_total"))
    # Free 0 of a disk of size 0 is what SABnzbd gives where it could not read the disk.
    disk = _scaled(head.get("diskspacetotal1"), _GIB)
    if working and disk and _scaled(head.get("diskspace1"), _GIB) == 0:
        reasons.append("no_space_left")
    limit = _count(head.get("speedlimit_abs"))
    if limit is not None and 0 < limit < words.NEAR_ZERO:
        reasons.append("speed_limit_near_zero")
    if servers is not None:
        if not servers:
            reasons.append("no_news_server_on")
        elif not any(marked(s.get("serveractive")) for s in servers):
            reasons.append("news_servers_blocked")
    return reasons, timer if paused else None, unchecked if servers_failed else []


def _servers_needed(head: dict[str, Any]) -> bool:
    """Whether the news servers are asked about: jobs are waiting, nothing is paused, the quota
    is not used up, and nothing is coming in. One more read, and only then."""
    if marked(head.get("paused")) or (_count(head.get("noofslots_total")) or 0) == 0:
        return False
    if marked(head.get("have_quota")) and _quota_left(head.get("left_quota")) == 0:
        return False
    speed = _scaled(head.get("kbpersec"), 1024)
    return speed == 0


async def queue(context: ToolContext, arguments: QueueInput) -> Queue:
    instance = choose_instance(context, KIND, arguments.instance)
    # One more than asked for tells whether some were left, however the app counts.
    body: dict[str, str | int] = {"start": arguments.offset, "limit": arguments.limit + 1}
    if arguments.category is not None:
        body["cat"] = arguments.category
    client = context.client(instance)
    matched: list[dict[str, Any]] | None = None
    servers: list[dict[str, Any]] | None = None
    servers_failed = False
    try:
        if arguments.download is None:
            section = await _section(client, "queue", instance, "queue", body)
        else:
            matched, section = await _with_download(
                client, "queue", instance, "queue", body, arguments.download
            )
        if _servers_needed(section):
            # The queue is the answer: a failure of this one read leaves out the reasons that need
            # it, and says so.
            try:
                servers = _status_servers(await _section(client, "fullstatus", instance, "status"))
            except (ToolError, ServiceError):
                servers_failed = True
    finally:
        await client.aclose()
    if matched is None:
        items = _slots(section)
        total = _count(section.get("noofslots"))
    else:
        items = matched[arguments.offset : arguments.offset + arguments.limit + 1]
        total = len(matched)
    _category_asked(items, "cat", arguments.category, instance)
    projected, note = await masking(POOL, _queue_project, items, arguments.limit)
    reasons, resumes, unchecked = _not_moving(section, servers, servers_failed)
    return Queue(
        instance=instance,
        total=total,
        returned=len(projected),
        truncated=len(items) > arguments.limit,
        items=projected,
        not_moving_because=reasons,
        not_moving_unchecked=unchecked,
        resumes_in_seconds=resumes,
        note=note,
    )


# --- sabnzbd_history ----------------------------------------------------------------------------


class HistoryInput(QueueInput):
    failed_only: bool = Field(default=False, description="Only jobs that failed")


class HistoryJob(ToolItem):
    download: str | None = Field(description=download_code.DESCRIPTION)
    name: str | None
    category: str | None
    state: str | None
    completed: str | None = Field(description="Null until the job is Completed or Failed")
    size_bytes: int | None
    download_seconds: int | None
    postprocess_seconds: int | None = Field(description="Null until the job is Completed or Failed")
    error: str | None


class History(ToolOutput):
    """A page of SABnzbd's history, newest first, jobs still in post-processing first of all.
    ``total`` is the number of jobs the filter matches, post-processing included."""

    counts_offset_rows = True
    items_field = "items"

    instance: str
    total: int | None
    returned: int
    truncated: bool
    items: list[HistoryJob]
    note: str | None = None

    def text(self) -> str:
        of = f" of {self.total}" if self.total is not None else ""
        lines = [f"{KIND} {self.instance}: {self.returned}{of} history jobs"]
        if self.note is not None:
            lines.append(self.note)
        for job in self.items:
            lines.append(f"{job.completed} {job.state}: {job.name}")
        return "\n".join(lines)


def _history_values(items: list[dict[str, Any]]) -> _Values:
    values = _Values()
    for item in items:
        values.secret(item.get("password"))
        values.messages(item.get("fail_message"))
        for field in ("url", "url_info"):
            link = item.get(field)
            if isinstance(link, str) and len(link) <= MAX_NAME * 4:
                if "://" in link:
                    values.url(link)
                if len(link.strip()) <= MAX_VALUE:
                    # Whole, as written: a link with no scheme is read by nothing else.
                    values.secret(link)
        name = item.get("name")
        if isinstance(name, str) and len(name) <= MAX_NAME:
            _, links, passwords = split_name(name)
            for link in links:
                values.url(link)
            for password in passwords:
                values.secret(password)
    return values


def _history_name(item: dict[str, Any]) -> object:
    """The job's name without the link SABnzbd appends to a failed fetch's, which is also the
    history's ``url``."""
    name = item.get("name")
    if not isinstance(name, str) or len(name) > MAX_NAME:
        return name
    link = item.get("url")
    if isinstance(link, str) and link.strip() and link.strip() in name:
        name = name[: name.index(link.strip())]
    return split_name(name)[0] or None


def _history_job(
    item: dict[str, Any],
    declared: masker.Declared | None,
    ids: JobIds,
    known: frozenset[str] = frozenset(),
) -> HistoryJob:
    size = _scaled(item.get("bytes"), 1)
    # A job still in post-processing comes with ``completed`` set to now and ``postproc_time``
    # 0: neither is a fact until the job is Completed or Failed.
    status = item.get("status")
    done = isinstance(status, str) and status.casefold() in {"completed", "failed"}
    return HistoryJob(
        download=download_code.code(item.get("nzo_id")),
        name=_field("job.name", without_ids(_history_name(item), ids), declared),
        category=_field("job.category", item.get("category"), declared),
        state=word(item.get("status")),
        completed=_time(item.get("completed")) if done else None,
        size_bytes=size if size is not None else _size(item.get("size")),
        download_seconds=_seconds(item.get("download_time")),
        postprocess_seconds=_seconds(item.get("postproc_time")) if done else None,
        error=_message(
            "job.error",
            item.get("fail_message"),
            declared,
            known=known,
            ids=ids,
        ),
    )


def _history_project(
    items: list[dict[str, Any]], limit: int
) -> tuple[list[HistoryJob], str | None]:
    deadline = time.monotonic() + DEADLINE
    shown = items[:limit]
    ids = JobIds(items)
    # The names of the jobs on this page: a word of a failure message that is one of them is a
    # release's name and not a host, whatever tags it has.
    known = frozenset(n for n in (_history_name(i) for i in items) if isinstance(n, str) and n)
    declared: masker.Declared | None = None
    if not _too_long(
        *(i.get("name") for i in shown),
        *(i.get("category") for i in shown),
        *(i.get("fail_message") for i in shown),
    ):
        declared = _history_values(items).declared()
    projected: list[HistoryJob] = []
    if declared is not None:
        try:
            declared.masker(frozenset(), current_held())
            for item in shown:
                _check(deadline)
                projected.append(_history_job(item, declared, ids, known))
            _check(deadline)
        except _Late:
            declared = None
    if declared is None:
        projected = [_history_job(item, None, ids, known) for item in shown]
    return projected, None if declared is not None else _note()


async def history(context: ToolContext, arguments: HistoryInput) -> History:
    instance = choose_instance(context, KIND, arguments.instance)
    body: dict[str, str | int] = {"start": arguments.offset, "limit": arguments.limit + 1}
    if arguments.category is not None:
        body["cat"] = arguments.category
    if arguments.failed_only:
        body["failed_only"] = 1
    client = context.client(instance)
    matched: list[dict[str, Any]] | None = None
    try:
        if arguments.download is None:
            section = await _section(client, "history", instance, "history", body)
        else:
            matched, _ = await _with_download(
                client, "history", instance, "history", body, arguments.download
            )
    finally:
        await client.aclose()
    if matched is None:
        items = _slots(section)
        total = _count(section.get("noofslots"))
    else:
        items = matched[arguments.offset : arguments.offset + arguments.limit + 1]
        total = len(matched)
    _category_asked(items, "category", arguments.category, instance)
    projected, note = await masking(POOL, _history_project, items, arguments.limit)
    return History(
        instance=instance,
        total=total,
        returned=len(projected),
        truncated=len(items) > arguments.limit,
        items=projected,
        note=note,
    )


# --- sabnzbd_transfer ---------------------------------------------------------------------------


PausedBecause = Literal[
    "all_activity", "timer", "quota", "post_processing_or_manual", "manual_or_schedule", "unknown"
]


class ServerTraffic(ToolItem):
    number: int = Field(
        description="Position in this list only: SABnzbd's traffic table lists every server, "
        "switched off ones too, in no order of priority, and sabnzbd_status lists only the "
        "switched-on ones by priority, so the same number is not the same server in the two"
    )
    name: str | None
    downloaded_total_bytes: int | None
    downloaded_month_bytes: int | None
    downloaded_week_bytes: int | None
    downloaded_day_bytes: int | None
    articles_tried: int | None = Field(
        description="Articles tried, summed over every day SABnzbd has a count for this server "
        "(since the server was added or its statistics were cleared): not a day, a week or a month"
    )
    articles_failed: int | None = Field(
        description="Articles that failed, over the same period as articles_tried"
    )


class Transfer(ToolOutput):
    """What SABnzbd is doing now: paused or not and why, speed and limit, the queue's size, free
    space, quota, and each news server's traffic. A byte count read from SABnzbd's own text
    ("1.2 GB") is as exact as that text."""

    instance: str
    paused: bool | None
    paused_because: PausedBecause | None = Field(
        description=(
            "Why it is paused, where it is: all_activity (everything, post-processing too), "
            "timer (a timed pause), quota (the quota is used up), post_processing_or_manual "
            "(jobs are in post-processing: SABnzbd waits for them when set to, and a pause by "
            "hand looks the same), manual_or_schedule (nothing is in post-processing), or "
            "unknown (this SABnzbd does not say whether jobs are in post-processing)"
        )
    )
    resumes_in_seconds: int | None = Field(description="Left of a timed pause")
    post_processing_jobs: int | None = Field(description="Jobs in post-processing, when asked")
    download_speed: int | None = Field(description="Bytes per second")
    download_limit: int | None = Field(description="Bytes per second; null when no limit is set")
    queued_jobs: int | None = Field(
        description="Jobs SABnzbd is working through: paused jobs and jobs being checked are not "
        "counted (read in 3.7.2, 4.5.3 and 5.2.0), so it can be smaller than the `total` of "
        "sabnzbd_queue, which counts every job"
    )
    queue_size_bytes: int | None
    queue_left_bytes: int | None
    eta_seconds: int | None
    free_bytes: int | None = Field(description="Free space in the download (incomplete) folder")
    total_bytes: int | None = Field(description="Size of the disk of the download folder")
    complete_free_bytes: int | None = Field(description="Free space in the complete folder")
    complete_total_bytes: int | None
    quota_bytes: int | None = Field(description="The quota, if one is set")
    quota_left_bytes: int | None
    warnings: int | None = Field(description="Warnings and errors SABnzbd keeps (sabnzbd_warnings)")
    downloaded_total_bytes: int | None
    downloaded_month_bytes: int | None
    downloaded_week_bytes: int | None
    downloaded_day_bytes: int | None
    servers: list[ServerTraffic] = Field(
        description="Every server SABnzbd has traffic for, numbered in this list only"
    )
    note: str | None = None

    def text(self) -> str:
        state = "paused" if self.paused else "running"
        why = f" ({self.paused_because})" if self.paused_because else ""
        return (
            f"{KIND} {self.instance}: {state}{why}, {self.download_speed} B/s, "
            f"{self.queued_jobs} queued, {len(self.whole().servers)} servers"
        )


def _total(stats: object) -> int | None:
    """An article count: the number, or the sum of a day-by-day table."""
    if isinstance(stats, dict):
        counts = [v for v in stats.values() if isinstance(v, int) and not isinstance(v, bool)]
        return sum(counts) if len(counts) == len(stats) else None
    return whole(stats) if isinstance(stats, int) else None


def _stats_servers(section: dict[str, Any]) -> list[tuple[str, dict[str, Any]]]:
    servers = section.get("servers")
    if not isinstance(servers, dict):
        return []
    return [(name, row) for name, row in servers.items() if isinstance(row, dict)][:100]


def _traffic(
    section: dict[str, Any], declared: masker.Declared | None
) -> tuple[list[ServerTraffic], str | None]:
    deadline = time.monotonic() + DEADLINE
    rows = _stats_servers(section)
    if declared is not None:
        declared.masker(frozenset(), current_held())
    made: list[ServerTraffic] = []
    for number_, (name, row) in enumerate(rows, start=1):
        try:
            _check(deadline)
        except _Late:
            declared = None
        made.append(
            ServerTraffic(
                number=number_,
                name=_field("server.name", name, declared) if name and len(name) < 300 else None,
                downloaded_total_bytes=_bytes(row.get("total")),
                downloaded_month_bytes=_bytes(row.get("month")),
                downloaded_week_bytes=_bytes(row.get("week")),
                downloaded_day_bytes=_bytes(row.get("day")),
                articles_tried=_total(row.get("articles_tried")),
                articles_failed=_total(row.get("articles_failed")),
            )
        )
    return made, None if declared is not None else _note()


def _bytes(value: object) -> int | None:
    found = _scaled(value, 1)
    return found if found is not None and found < 2**62 else None


def _pause_reason(
    paused: bool | None,
    *,
    everything: bool | None,
    timer: int | None,
    quota_spent: bool,
    processing: int | None,
) -> PausedBecause | None:
    if not paused:
        return None
    if everything:
        return "all_activity"
    if timer is not None:
        return "timer"
    if quota_spent:
        return "quota"
    if processing is None:
        return "unknown"
    return "post_processing_or_manual" if processing > 0 else "manual_or_schedule"


def _timer(value: object) -> int | None:
    """Seconds left of a timed pause (``pause_int``: ``"0"`` for none, ``"m:ss"``)."""
    left = _clock(value)
    return left if left else None


def _transfer_names(stats: dict[str, Any]) -> masker.Declared | None:
    values = _Values()
    for name, _ in _stats_servers(stats):
        values.hosts(name)
    return values.declared()


async def transfer(context: ToolContext, arguments: InstanceInput) -> Transfer:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)
    try:
        head = await _section(client, "queue", instance, "queue", {"limit": 1})
        stats = await _post(client, "server_stats", instance)
        paused = marked(head.get("paused"))
        timer = _timer(head.get("pause_int"))
        everything = marked(head.get("paused_all"))
        have_quota = marked(head.get("have_quota"))
        quota_left = _quota_left(head.get("left_quota")) if have_quota else None
        quota_spent = bool(have_quota) and quota_left == 0
        processing: int | None = None
        if paused and not everything and timer is None and not quota_spent:
            # A pause by hand, by the schedule or while SABnzbd waits for post-processing
            # all read the same in the queue; the history says whether jobs are in it. It is
            # asked for one job: ``ppslots`` counts the jobs in post-processing whatever the
            # limit is (4.x and 5.x; 3.x has none).
            section = await _section(client, "history", instance, "history", {"limit": 1})
            processing = _count(section.get("ppslots"))
    finally:
        await client.aclose()
    declared = await masking(POOL, _transfer_names, stats)
    servers, note = await masking(POOL, _traffic, stats, declared)
    free = _scaled(head.get("diskspace1"), _GIB)
    complete_free = _scaled(head.get("diskspace2"), _GIB)
    speed = _scaled(head.get("kbpersec"), 1024)
    left = _scaled(head.get("mbleft"), _MIB)
    eta = _clock(head.get("timeleft"))
    # ``speedlimit`` can stay at "100" after a limit is taken off, so only ``speedlimit_abs``
    # (bytes per second, "0" for none) says whether there is one.
    limit = _count(head.get("speedlimit_abs")) or None
    return Transfer(
        instance=instance,
        paused=paused,
        paused_because=_pause_reason(
            paused,
            everything=everything,
            timer=timer,
            quota_spent=quota_spent,
            processing=processing,
        ),
        resumes_in_seconds=timer,
        post_processing_jobs=processing,
        download_speed=speed if speed is not None else _size(head.get("speed")),
        download_limit=limit,
        queued_jobs=_count(head.get("noofslots_total")),
        queue_size_bytes=_scaled(head.get("mb"), _MIB),
        queue_left_bytes=left,
        eta_seconds=eta if eta and left else None,
        free_bytes=free,
        total_bytes=_scaled(head.get("diskspacetotal1"), _GIB),
        complete_free_bytes=complete_free,
        complete_total_bytes=_scaled(head.get("diskspacetotal2"), _GIB),
        quota_bytes=_size(head.get("quota")) if have_quota else None,
        quota_left_bytes=quota_left,
        warnings=_count(head.get("have_warnings")),
        downloaded_total_bytes=_bytes(stats.get("total")),
        downloaded_month_bytes=_bytes(stats.get("month")),
        downloaded_week_bytes=_bytes(stats.get("week")),
        downloaded_day_bytes=_bytes(stats.get("day")),
        servers=servers,
        note=note,
    )


# --- sabnzbd_status -----------------------------------------------------------------------------


class ServerState(ToolItem):
    number: int = Field(
        description="Position in this list only: it holds the switched-on servers by priority, "
        "and sabnzbd_transfer lists every server, switched off ones too, in no order of "
        "priority, so the same number is not the same server in the two"
    )
    name: str | None
    active: bool | None = Field(description="Whether the server is enabled and not blocked")
    connections_active: int | None
    connections_total: int | None
    ssl: bool | None
    priority: int | None = Field(description="0 is the first server SABnzbd tries")
    optional: bool | None
    download_speed: int | None = Field(description="Bytes per second")
    warning: str | None
    error: str | None


class Status(ToolOutput):
    """SABnzbd's version and its switched-on news servers' connections, by priority, numbered in
    this list only (``sabnzbd_transfer`` numbers its own list). The server's address,
    canonical name and every folder, log path and file name SABnzbd reports are left out."""

    instance: str
    version: str | None
    returned: int
    servers: list[ServerState]
    note: str | None = None

    def text(self) -> str:
        lines = [
            f"{KIND} {self.instance}: version {self.version or 'unknown'}, "
            f"{self.returned} news servers"
        ]
        for server in self.servers:
            lines.append(
                f"{server.number} {server.name}: {server.connections_active}/"
                f"{server.connections_total} connections"
            )
        return "\n".join(lines)


def _status_servers(section: dict[str, Any]) -> list[dict[str, Any]]:
    return [s for s in as_list_or_empty(section.get("servers")) if isinstance(s, dict)][:100]


def _status_values(
    rows: list[dict[str, Any]], stats: dict[str, Any] | None = None
) -> masker.Declared | None:
    """Every name SABnzbd gives a news server. ``server_stats`` keys are the config keyword and
    ``servername`` is the display name: they are different strings, so they are never matched
    to each other, and both are hidden."""
    values = _Values()
    if stats is not None:
        for name, _ in _stats_servers(stats):
            values.hosts(name)
    for row in rows:
        values.hosts(row.get("servername"))
        values.hosts(row.get("servercanonname"))
        values.address(row.get("serveripaddress"))
        values.messages(row.get("serverwarning"), row.get("servererror"))
    return values.declared()


def _state(rows: list[dict[str, Any]], declared: masker.Declared | None) -> list[ServerState]:
    deadline = time.monotonic() + DEADLINE
    if declared is not None:
        declared.masker(frozenset(), current_held())
    made: list[ServerState] = []
    for number_, row in enumerate(rows, start=1):
        try:
            _check(deadline)
        except _Late:
            declared = None
        speed = _size(row.get("serverbps"))
        made.append(
            ServerState(
                number=number_,
                name=_field("server.name", row.get("servername"), declared),
                active=marked(row.get("serveractive")),
                connections_active=_count(row.get("serveractiveconn")),
                connections_total=_count(row.get("servertotalconn")),
                ssl=marked(row.get("serverssl")),
                priority=_count(row.get("serverpriority")),
                optional=marked(row.get("serveroptional")),
                download_speed=speed,
                warning=_message(
                    "server.warning", row.get("serverwarning"), declared, about_a_server=True
                ),
                error=_message(
                    "server.error", row.get("servererror"), declared, about_a_server=True
                ),
            )
        )
    return made


async def status(context: ToolContext, arguments: InstanceInput) -> Status:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)
    try:
        section = await _section(client, "fullstatus", instance, "status")
        # The config keywords, for masking only: a warning of a server may name either.
        stats = await _post(client, "server_stats", instance)
    finally:
        await client.aclose()
    rows = _status_servers(section)
    declared = await masking(POOL, _status_values, rows, stats)
    servers = await masking(POOL, _state, rows, declared)
    return Status(
        instance=instance,
        version=clean_version(section.get("version")),
        returned=len(servers),
        servers=servers,
        note=None if declared is not None else _note(),
    )


# --- sabnzbd_warnings ---------------------------------------------------------------------------


class WarningsInput(PagedInput):
    narrows = ("since_hours",)
    pages_by = "offset"
    offset: int = Field(default=0, ge=0, le=1_000_000, description="Warnings to skip")
    since_hours: int = Field(
        default=24, ge=1, le=720, description="Only warnings from this many hours back"
    )


class LogEntry(ToolItem):
    level: str | None
    time: str | None
    text: str | None


class Warnings(ToolOutput):
    """The warnings and errors SABnzbd keeps until it restarts or they are cleared, newest first,
    from the last ``since_hours`` hours. SABnzbd keeps only the last few, so ``total`` is of
    those. ``mode=warnings`` takes no start or limit (``_api_warnings`` of 5.2.0 reads ``name``
    and ``output`` only), so the app's whole list is read and the page is cut from it."""

    items_field = "items"
    counts_offset_rows = True

    instance: str
    total: int
    returned: int
    truncated: bool
    items: list[LogEntry]
    note: str | None = None

    def text(self) -> str:
        lines = [f"{KIND} {self.instance}: {self.returned} of {self.total} warnings"]
        lines.extend(f"{e.time} {e.level}: {e.text}" for e in self.items)
        return "\n".join(lines)


def _log_entries(
    entries: list[dict[str, Any]], names: masker.Declared | None, offset: int, limit: int
) -> list[LogEntry]:
    deadline = time.monotonic() + DEADLINE
    if names is not None:
        names.masker(frozenset(), current_held())
    made: list[LogEntry] = []
    for entry in entries[offset : offset + limit]:
        try:
            _check(deadline)
        except _Late:
            names = None
        made.append(
            LogEntry(
                level=word(entry.get("type")),
                time=_time(entry.get("time")),
                text=_message("warning.text", entry.get("text"), names),
            )
        )
    return made


def _recent(data: object, since: float) -> list[dict[str, Any]]:
    """The entries from ``since`` on, newest first."""
    found = [e for e in as_list_or_empty(data) if isinstance(e, dict)]
    recent = [e for e in found if (whole(e.get("time")) or 0) >= since]
    return sorted(recent, key=lambda e: whole(e.get("time")) or 0, reverse=True)


def _warning_values(
    stats: dict[str, Any], rows: list[dict[str, Any]], entries: list[dict[str, Any]]
) -> masker.Declared | None:
    """The news servers' names (the config keywords of ``server_stats`` and the display names of
    ``fullstatus``, never matched to each other) and the links in the warnings."""
    values = _Values()
    for name, _ in _stats_servers(stats):
        values.hosts(name)
    for row in rows:
        values.hosts(row.get("servername"))
        values.hosts(row.get("servercanonname"))
        values.address(row.get("serveripaddress"))
    for entry in entries[:500]:
        values.messages(entry.get("text"))
    return values.declared()


async def warnings(context: ToolContext, arguments: WarningsInput) -> Warnings:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)
    try:
        data = await _post(client, "warnings", instance)
        # The server names, for masking: a warning about a server names its host.
        stats = await _post(client, "server_stats", instance)
        shown = await _section(client, "fullstatus", instance, "status")
    finally:
        await client.aclose()
    rows = _status_servers(shown)
    entries = _recent(data.get("warnings"), time.time() - arguments.since_hours * 3600)
    declared = await masking(POOL, _warning_values, stats, rows, entries)
    made = await masking(POOL, _log_entries, entries, declared, arguments.offset, arguments.limit)
    return Warnings(
        instance=instance,
        total=len(entries),
        returned=len(made),
        truncated=arguments.offset + len(made) < len(entries),
        items=made,
        note=None if declared is not None else _note(),
    )


# --- sabnzbd_categories -------------------------------------------------------------------------


class Categories(ToolOutput):
    """SABnzbd's category names; ``*`` is the default category."""

    cut_field = "categories"

    instance: str
    categories: list[str]
    left_unread: int = Field(
        default=0,
        exclude_if=lambda value: value == 0,
        description="How many names past the first 500 were not read",
    )

    def own_notes(self) -> list[str]:
        if not self.left_unread:
            return []
        return [f"Only the first 500 names are read: {self.left_unread} more are not shown."]

    def text(self) -> str:
        head = f"{KIND} {self.instance}: {len(self.categories)} categories"
        return "\n".join([head, *self.categories, *self.own_notes()])


async def categories(context: ToolContext, arguments: InstanceInput) -> Categories:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)
    try:
        data = await _post(client, "categories", instance)
    finally:
        await client.aclose()
    names = as_list(data.get("categories"), KIND, instance)
    nothing = masker.Declared()
    found = (text(KIND, "category.name", n, declared=nothing) for n in names[:500])
    return Categories(
        instance=instance,
        categories=[c for c in found if c is not None],
        left_unread=max(len(names) - 500, 0),
    )


# --- the status check ---------------------------------------------------------------------------


async def probe(client: ServiceClient) -> Probe:
    """The version, then a read that needs the key: ``version`` answers without one."""
    # ``__version__`` is a number, or the branch name in a build from a branch (version.py): any
    # version-shaped text, but the key must be there.
    version = clean_version((await _post(client, "version", client.instance)).get("version"))
    if version is None:
        raise unexpected(KIND, client.instance)
    try:
        await _post(client, "queue", client.instance, {"limit": 1})
    except ToolError as error:
        return Probe(version=version, problem=str(error))
    return Probe(version=version)


_STILL_HISTORY: Final = (
    " A news server's host in a message is hidden by its form in any language, and so can a "
    "release's name that has no tag SABnzbd's reader knows (it then shows as a host marker: "
    "it is no server). This tool reads no server list, so a host of one plain word shows in a "
    "translated sentence here whatever the server's keyword, and so can one a server's own "
    "reply names."
)

_STILL: Final = (
    " A news server's host in a message is hidden by its form in any language, and so can a "
    "release's name that has no tag SABnzbd's reader knows (it then shows as a host marker: "
    "it is no server). A host of one plain word in a translated sentence shows where the "
    "server's keyword is not `host:port`, and so can one a server's own reply names."
)

_PAGE_NOTE: Final = (
    "Pages: `limit` and `offset`. `total` is SABnzbd's own count of the jobs the filter matches."
)

TOOLS: Final = (
    ToolSpec(
        name="sabnzbd_queue",
        title="SABnzbd queue",
        description=(
            "SABnzbd's download queue in its own order: a `download` code (the same code "
            "as the arrs' queue and a client's list give for this download; `download` as an "
            "argument lists that one job, with its total), name, category, state (SABnzbd's own "
            "word) and standing (the same words as the other download clients), priority, "
            "size, bytes left, progress, time left (only where SABnzbd knows it), when it was "
            "added and its labels. " + _PAGE_NOTE + " Never a job's password or script, or its id: "
            "the code stands for it, in a name or a message too. A job whose id is shorter than "
            "16 characters has no code (SABnzbd's own are longer), and two such jobs of one name "
            "can be told apart only by their place in the list. A job "
            "name is cut before any link or {{password}} in it. `not_moving_because` says why the "
            "whole queue does not move where SABnzbd states it: paused, paused for a time (with "
            "`resumes_in_seconds`), quota used up, no free space, a speed limit under 10 KiB/s, "
            "and, only when jobs wait with no speed and nothing else explains it, one more read "
            "of the news servers: none switched on, or none accepting a connection. SABnzbd does "
            "not say whether a pause is a schedule's or a person's. Empty means SABnzbd states "
            "no reason, not that the queue moves. `total` counts every job, paused ones too, "
            "and sabnzbd_transfer's `queued_jobs` does not count paused jobs or jobs being "
            "checked, so it can be smaller."
        ),
        service=KIND,
        input_model=QueueInput,
        output_model=Queue,
        run=queue,
        requests=("queue", "fullstatus"),
    ),
    ToolSpec(
        name="sabnzbd_history",
        title="SABnzbd history",
        description=(
            "SABnzbd's finished jobs, newest first, with jobs still in post-processing first: "
            "a `download` code (as in the queue; also an argument), name, category, state "
            "(Completed, Failed, Extracting and so on), when it "
            "completed, size, download and post-processing seconds and the failure message. "
            + _PAGE_NOTE
            + " With `failed_only`, SABnzbd 3.x also lists jobs still in "
            "post-processing: read `state`. A failed job fetched from a link has the link in "
            "its name: it is cut, and nothing of it is shown. No field is a url, path, password, "
            "script output or archive; a path inside a failure message follows the owner's "
            "masking setting. A job has no id field: its `download` code stands for it, in a "
            "name or a message too, and a job with no code (an id under 16 characters) can be "
            "told from another of its name only by its place in the list." + _STILL_HISTORY
        ),
        service=KIND,
        input_model=HistoryInput,
        output_model=History,
        run=history,
        requests=("history",),
    ),
    ToolSpec(
        name="sabnzbd_transfer",
        title="SABnzbd transfer",
        description=(
            "Whether SABnzbd is paused and why (SABnzbd also reports paused while it waits for "
            "post-processing, and a resume does not end that wait), speed and limit, queue size "
            "and time left, free space of the download and complete folders, quota, warnings "
            "kept and each news server's traffic and article counts, the name hidden. A server's "
            "number is its place in this list only, not the one of sabnzbd_status. `queued_jobs` "
            "does not count paused jobs or jobs being checked, so it can be smaller than the "
            "`total` of sabnzbd_queue, which counts every job."
        ),
        service=KIND,
        input_model=InstanceInput,
        output_model=Transfer,
        run=transfer,
        requests=("queue", "history", "server_stats"),
    ),
    ToolSpec(
        name="sabnzbd_status",
        title="SABnzbd news servers",
        description=(
            "SABnzbd's version and each news server's state: active, connections, TLS, priority, "
            "speed, warning and error, the name hidden. A server's number is its place in this "
            "list of the switched-on servers only, not the one of sabnzbd_transfer. No field is "
            "the server's address, a folder or a log path." + _STILL
        ),
        service=KIND,
        input_model=InstanceInput,
        output_model=Status,
        run=status,
        requests=("fullstatus", "server_stats"),
    ),
    ToolSpec(
        name="sabnzbd_warnings",
        title="SABnzbd warnings",
        description=(
            "The warnings and errors SABnzbd keeps (they stay until it restarts or they are "
            "cleared): level, time and text, newest first, from the last `since_hours` hours "
            "(24 by default). Never clears them." + _STILL
        ),
        service=KIND,
        input_model=WarningsInput,
        output_model=Warnings,
        run=warnings,
        requests=("warnings", "server_stats", "fullstatus"),
    ),
    ToolSpec(
        name="sabnzbd_categories",
        title="SABnzbd categories",
        description="SABnzbd's category names (`*` is the default). Never their folders.",
        service=KIND,
        input_model=InstanceInput,
        output_model=Categories,
        run=categories,
        requests=("categories",),
    ),
)

SABNZBD: Final = ServiceKind(
    values=frozenset(
        {ValueKind.ADDRESS, ValueKind.EMAIL, ValueKind.USER_NAME, ValueKind.FILE_PATH}
    ),
    schema=SCHEMA,
    request_list=REQUESTS,
    probe=probe,
    probe_requests=("version", "queue"),
    tools=TOOLS,
    body_credentials=body_credentials,
)
