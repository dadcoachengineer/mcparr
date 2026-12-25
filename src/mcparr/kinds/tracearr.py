"""Tracearr (issue #391): what is playing, play history, what was watched, and rule violations.

Tracearr (read 2026-12-24 at v3.4.0, ``apps/server/src/routes/publicV2/`` and
``routes/publicV2.openapi.ts``; AGPL-3.0, read for facts only: paths, field names and values, and
nothing copied. ``publicV2/`` is the same in v3.3.3) watches Plex, Jellyfin and Emby servers. Its
public API v2 answers under ``[<base path>]/api/v2/public/``, every route a GET behind
``authenticatePublicApi`` (``plugins/auth.ts``).

**One key reaches more than this.** Tracearr has no read-only key, and the same key is accepted by
its v1 public API, which has ``POST /api/v1/public/streams/:id/terminate``. MCParr's request list
holds GET under ``/api/v2/public/`` only, each path exact, and the one id a path takes is checked
by ``{id:uuid}``, so no tool, argument or crafted id can reach a POST, a v1 path or any other path.
The version is read from v2 (``GET /servers`` answers ``tracearr_version``), so v1's ``/health``,
the one place v1 would have been needed, is not on the list.

Requests, each confirmed in the files named:

- ``GET /servers`` (the probe, and ``tracearr_status``; ``servers.ts``): Tracearr's own database
  and the health its poller cached in Redis. A server is never contacted.
- ``GET /streams`` (``streams.ts``): the sessions Tracearr cached, with their identity from its
  database. ``summary`` is never sent.
- ``GET /history`` (``history.ts``, ``shared.ts``): Tracearr's database. Only the filters named
  below are sent; ``media_id`` and ``rating_key``, which resolve a title, are not.
- ``GET /watched-media`` (``watchedMedia.ts``) and ``GET /top-media`` (``topMedia.ts``): Tracearr's
  database and a cache in its own Redis.
- ``GET /violations`` and ``GET /violations/{id}`` (``violations.ts``): its database.

None of them asks a media server, an indexer, a tracker, a metadata provider or a news server (PRD
R1): the ``fetch`` calls in ``services/imageProxy.ts`` serve the image proxy, which the URL
builders ``buildPosterUrl`` and ``buildAvatarUrl`` only point at, and no route here calls it.

The key goes in ``Authorization: Bearer <key>`` (``authenticatePublicApi``), never in a URL.
Tracearr refuses a key that does not start with ``trr_pub_`` and one that is not an owner's.

Violations: ``data`` is free-form and holds, for a session rule, the client's ``ipAddress`` and
the session's ``mediaTitle``. It is never returned. What is named: the rule's name, its severity,
when, the user, and for each condition recorded as met a test as the rule's owner set it: what its
``field`` measures (a closed list in ``packages/shared/src/automations/conditions.ts``, worded
here), its operator in words and its limit, which is shown only if it is a number, a yes or no or
a word from Tracearr's fixed lists. A test on a country, an address range, a client, a user, a
library or a media server gives its words and no value. The sentence never says more than the
test: a rule can be negated. An action's ``error_message`` can hold a host or a path and is not
read. Tracearr's v2 schema has no location.

The key is limited per minute (240 unless the owner changed ``publicApiRateLimitPerMinute``;
``publicV2/rateLimitCache.ts``), by one budget for every v2 route. Each tool sends one request.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Annotated, Any, Final, Self

from pydantic import Field, model_validator

from mcparr import person_code, reasons
from mcparr.kinds.base import Probe, ServiceKind, clean_version
from mcparr.kinds.common import (
    NOT_SHOWN_AS_PLAYED,
    InstanceInput,
    PersonCode,
    RatingKeyNumber,
    as_dict,
    as_list,
    choose_instance,
    device_text,
    get_json,
    library_item_key,
    number,
    plain_word,
    read_rows,
    text,
    unexpected,
    when,
    word,
)
from mcparr.kinds.servarr import schema
from mcparr.masking_policy import ValueKind
from mcparr.outbound.client import ServiceClient, ServiceError
from mcparr.outbound.rules import RequestList, RequestRule
from mcparr.safety import masker
from mcparr.safety.shown import declare, declared_names
from mcparr.safety.urls import url_literals
from mcparr.tools.registry import (
    AppError,
    BadArguments,
    ToolContext,
    ToolError,
    ToolItem,
    ToolOutput,
    ToolSpec,
)

KIND: Final = "tracearr"
MAX_SESSIONS: Final = 100
# Tracearr's users are read this many pages of this size at most, for a person code.
MAX_USER_PAGES: Final = 5
USERS_PAGE: Final = 100
MAX_SERVERS: Final = 50
MAX_PAGE: Final = 100
DEFAULT_PAGE: Final = 25
RATE_LIMIT: Final = 240

SCHEMA: Final = schema(KIND)
_API: Final = "/api/v2/public"

REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        RequestRule("servers", "GET", f"{_API}/servers"),
        RequestRule("streams", "GET", f"{_API}/streams"),
        RequestRule(
            "history",
            "GET",
            f"{_API}/history",
            free_query=frozenset(
                {
                    "pageSize",
                    "cursor",
                    "user_id",
                    "media_type",
                    "watched",
                    "since",
                    "until",
                    "imdb_id",
                    "tmdb_id",
                    "tvdb_id",
                    "rating_key",
                    "server_id",
                }
            ),
        ),
        RequestRule(
            "watched",
            "GET",
            f"{_API}/watched-media",
            free_query=frozenset({"pageSize", "cursor", "user_id", "media_type", "min_state"}),
        ),
        RequestRule(
            "top",
            "GET",
            f"{_API}/top-media",
            free_query=frozenset({"pageSize", "cursor", "media_type", "days", "sort"}),
        ),
        RequestRule(
            "violations",
            "GET",
            f"{_API}/violations",
            free_query=frozenset(
                {"pageSize", "cursor", "user_id", "severity", "acknowledged", "since", "until"}
            ),
        ),
        RequestRule("violation", "GET", f"{_API}/violations/{{id:uuid}}"),
        # The media server's id of each user's account, which no other route carries: its
        # history, violations and streams name Tracearr's own user ids. Removed accounts are kept,
        # since their plays are in the history.
        RequestRule(
            "users",
            "GET",
            f"{_API}/users",
            fixed_query={"include_removed": "true"},
            free_query=frozenset({"pageSize", "cursor"}),
        ),
    ),
)

# --- arguments -----------------------------------------------------------------------------------

_UUID: Final = r"^[0-9A-Fa-f]{8}(?:-[0-9A-Fa-f]{4}){3}-[0-9A-Fa-f]{12}$"
_CURSOR: Final = re.compile(r"[A-Za-z0-9_=-]{1,200}")
_DAY: Final = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")
_UUID_VALUE: Final = re.compile(_UUID)

_MOMENT: Final = (
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}"
    r"(T[0-9]{2}:[0-9]{2}(:[0-9]{2}(\.[0-9]{1,6})?)?(Z|[+-][0-9]{2}:[0-9]{2}))?$"
)


def _user_id(description: str = "A Tracearr user id, from an earlier result") -> Any:
    return Field(default=None, pattern=_UUID, max_length=36, description=description)


_PERSON: Final = (
    person_code.DESCRIPTION
    + " Made from the media server's id of the account, which Tracearr's users route gives: "
    "null if that route cannot be read (person_note says so), for an account beyond the first "
    f"{MAX_USER_PAGES * USERS_PAGE} users, and for a Plex account Tracearr holds as the local id "
    "1. The same name on two servers is two people unless the same account id says it is one"
)
_PERSON_NOTE: Final = (
    "Why person is null for plays that have an account Tracearr's users should name: its users "
    "could not be read, the account is beyond the users MCParr reads, or Tracearr's users do "
    "not list it. Empty otherwise"
)
_PERSON_FILTER: Final = (
    "Only this person's, by the `person` code of an earlier answer of any app (not an id). "
    "Tracearr's users are looked up for it, so it fails if its users cannot be read, and if "
    "none is that person only when the whole list was read; it asks for user_id when more than "
    "one Tracearr user is. It finds the Tracearr user, so it also returns that user's plays on "
    "their other accounts (another media server), whose person codes differ. Not with user_id"
)


def _one_of_user_and_person(user_id: object, person: object) -> None:
    if user_id is not None and person is not None:
        raise ValueError("give user_id or person, not both")


def _moment(description: str) -> Any:
    return Field(default=None, pattern=_MOMENT, max_length=40, description=description)


class PageInput(InstanceInput):
    pages_by = "cursor"
    limit: int = Field(
        default=DEFAULT_PAGE, ge=1, le=MAX_PAGE, description=f"Most items (1 to {MAX_PAGE})"
    )
    cursor: str | None = Field(
        default=None,
        pattern=r"^[A-Za-z0-9_=-]{1,200}$",
        max_length=200,
        description="next_cursor of the last result, to read the page after it",
    )


# --- the answer of Tracearr ---------------------------------------------------------------------


def _clear(error: ServiceError, rule: str = "") -> ServiceError:
    """A refused request, said as what it means. Tracearr's own message is not repeated."""
    reasons = {
        400: "Tracearr refused the arguments as invalid",
        401: "Tracearr refused the API key: it is wrong, was replaced in Tracearr's settings, "
        "or is not a key from there",
        403: "the API key is not an owner account's, which Tracearr's public API needs",
        404: "Tracearr has no such route or record: check the URL, including any base path, "
        "and that Tracearr is a release with public API v2",
        429: f"Tracearr's limit on requests for this key is reached ({RATE_LIMIT} a minute "
        "unless its owner changed it); wait a minute and ask again. Each tool here sends "
        "one request",
    }
    reason = reasons.get(error.status) if error.status is not None else None
    if rule == "violation" and error.status == 404:
        # violations.ts answers 404 for an id it has none of, and for one an owner dismissed.
        reason = "Tracearr has no violation with that id, or it was dismissed"
    if reason is None:
        return error
    return ServiceError(error.kind, error.instance, reason, error.status, code=error.code)


async def _get(
    context: ToolContext,
    instance: str,
    rule: str,
    *,
    path: Mapping[str, str] | None = None,
    query: Mapping[str, str | int] | None = None,
) -> Any:
    client = context.client(instance)
    try:
        return await get_json(client, rule, path=path, query=query)
    except ServiceError as error:
        raise _clear(error, rule) from None
    finally:
        await client.aclose()


def headers(credentials: Mapping[str, str]) -> Mapping[str, str]:
    return {"Authorization": f"Bearer {credentials['api_key']}"}


MAX_ROWS: Final = 1000


def _rows(value: object, instance: str) -> tuple[list[dict[str, Any]], str | None]:
    """The records of a cursor page (``data``) and its ``meta.nextCursor``. A cursor that is not
    the kind Tracearr writes (a base64url text) is not read as the end of the list: the answer
    is refused as one MCParr cannot read. Every record is kept (Tracearr's page size is its own
    to honor); past ``MAX_ROWS`` the rest is cut and no cursor is given, as a cursor would skip
    them."""
    page = as_dict(value, KIND, instance)
    rows = read_rows(page.get("data"), KIND, instance)
    meta = page.get("meta")
    cursor = meta.get("nextCursor") if isinstance(meta, dict) else None
    if cursor is not None and not (isinstance(cursor, str) and _CURSOR.fullmatch(cursor)):
        raise unexpected(KIND, instance)
    if len(rows) > MAX_ROWS:
        return rows[:MAX_ROWS], None
    return rows, cursor


@dataclass(frozen=True)
class _UserList:
    """What a read of Tracearr's users gave: the rows, whether the whole list was read, and, if
    a read failed, why (in words for the assistant, never Tracearr's own message)."""

    rows: list[dict[str, Any]]
    complete: bool
    failure: str | None = None


def _why(error: Exception) -> str:
    """Why a read of the users failed, in a fixed phrase: the status Tracearr answered, that it did
    not answer (in time, or at all), or that its answer was not in a form MCParr reads."""
    status = error.status if isinstance(error, ServiceError) else None
    if isinstance(error, ServiceError) and status is None:
        return {
            reasons.TIMED_OUT: "it did not answer in time",
            reasons.UNREACHABLE: "it could not be reached",
        }.get(error.code, "it did not answer")
    phrases = {
        401: "Tracearr refused the API key",
        403: "the API key is not an owner account's",
        404: "this Tracearr has no users route (an older release)",
        429: "Tracearr's limit on requests for this key was reached",
    }
    if status is None:
        return "its answer was not in a form MCParr reads"
    return phrases.get(status, f"Tracearr answered HTTP {status}")


async def _users(
    context: ToolContext, instance: str, done: Callable[[list[dict[str, Any]]], bool]
) -> _UserList:
    """Tracearr's users, with the accounts each has on its media servers, read page by page until
    ``done`` says the rows read are enough, the list ends, or :data:`MAX_USER_PAGES` pages are
    read. A read that fails stops there and says why: it is never taken for a list that ended."""
    rows: list[dict[str, Any]] = []
    cursor: str | None = None
    for _ in range(MAX_USER_PAGES):
        query: dict[str, str | int] = {"pageSize": USERS_PAGE}
        if cursor is not None:
            query["cursor"] = cursor
        try:
            page, cursor = _rows(await _get(context, instance, "users", query=query), instance)
        except (ServiceError, ToolError) as error:
            return _UserList(rows, False, _why(error))
        rows.extend(page)
        if done(rows):
            return _UserList(rows, cursor is None)
        if cursor is None:
            return _UserList(rows, True)
    return _UserList(rows, False)


def _accounts(user: Mapping[str, Any]) -> list[dict[str, Any]]:
    accounts = user.get("accounts")
    return [a for a in accounts if isinstance(a, dict)] if isinstance(accounts, list) else []


def _account_person(account: Mapping[str, Any]) -> str | None:
    kind = account.get("server_type")
    if not isinstance(kind, str):
        return None
    return person_code.code(kind, account.get("external_user_id"))


def _wanted(rows: Sequence[Mapping[str, Any]]) -> set[str]:
    """The Tracearr ids of the accounts the rows name (``user.server_user_id``)."""
    found: set[str] = set()
    for row in rows:
        user = row.get("user")
        key = _identity(user.get("server_user_id")) if isinstance(user, dict) else None
        if key is not None:
            found.add(key)
    return found


async def _people(
    context: ToolContext, instance: str, rows: Sequence[Mapping[str, Any]]
) -> tuple[dict[str, str], str | None]:
    """The person code of each account the rows name, by the account's Tracearr id: only those
    that have one. An account whose server or id is not one a code can be made from is left out.
    The second value says why codes are null, when the cause is MCParr's reading and not the
    account: the users could not be read, or the account is beyond the users that are read."""
    wanted = _wanted(rows)
    if not wanted:
        return {}, None
    found: dict[str, str] = {}
    listed: set[str] = set()

    def done(users: list[dict[str, Any]]) -> bool:
        found.clear()
        listed.clear()
        for user in users:
            for account in _accounts(user):
                key = _identity(account.get("server_user_id"))
                if key in wanted:
                    listed.add(key)
                    code = _account_person(account)
                    if code is not None:
                        found[key] = code
        return len(listed) == len(wanted)

    users = await _users(context, instance, done)
    done(users.rows)
    if users.failure is not None:
        return found, f"person is null where Tracearr's users could not be read: {users.failure}"
    if not users.complete and len(listed) < len(wanted):
        return found, (
            f"person is null for plays whose account is not among the first {len(users.rows)} "
            "Tracearr users, the most recent first, which is all that is read"
        )
    if len(listed) < len(wanted):
        return found, (
            "person is null for plays whose account Tracearr's users do not list "
            "(the whole list was read)"
        )
    return found, None


async def _person_user(context: ToolContext, instance: str, person: str) -> str:
    """The Tracearr user id of the one user who is this person: the filter ``user_id`` takes. A
    code no Tracearr user has, or one that more than one has, is said, not guessed at. Only a list
    read to its end can say that no user has the code."""
    users = await _users(context, instance, lambda _: False)
    if users.failure is not None:
        raise AppError(f"person: Tracearr's users could not be read: {users.failure}")
    found = [
        key
        for user in users.rows
        if (key := _identity(user.get("id"))) is not None
        and any(_account_person(a) == person for a in _accounts(user))
    ]
    if not found and not users.complete:
        raise BadArguments(
            f"person: not among the first {len(users.rows)} Tracearr users, the most recent "
            "first, which is all that is read; it may be a user beyond them: give user_id"
        )
    if not found:
        raise BadArguments("person: no Tracearr user has that code")
    if len(found) > 1:
        raise BadArguments(
            f"person: {len(found)} Tracearr users are this person; give user_id for one of: "
            + ", ".join(found[:5])
        )
    return found[0]


def _end_of(until: str | None) -> str | None:
    """``until`` as Tracearr compares it (``<=``). A date alone is read by Tracearr as the start of
    that day (UTC), which would leave the day out: it is sent as that day's last millisecond."""
    if until is not None and _DAY.fullmatch(until):
        return f"{until}T23:59:59.999Z"
    return until


def _query(arguments: PageInput) -> dict[str, str | int]:
    query: dict[str, str | int] = {"pageSize": arguments.limit}
    if arguments.cursor is not None:
        query["cursor"] = arguments.cursor
    return query


def _identity(value: object) -> str | None:
    """An id a client passes back, as Tracearr wrote it, if it is a UUID."""
    if isinstance(value, str) and _UUID_VALUE.fullmatch(value):
        return word(value, max_length=36, identifier=True)
    return None


_DIGITS: Final = re.compile(r"[0-9]{1,15}(?:\.[0-9]{1,6})?")


def _amount(value: object) -> float | None:
    """A number Tracearr sends, which for the lengths of a play (``progress_ms``,
    ``total_duration_ms``) is the text of a number: a plain run of digits is read as one."""
    if isinstance(value, str):
        return float(value) if _DIGITS.fullmatch(value) else None
    return number(value)


def _seconds(value: object) -> int | None:
    """Whole seconds of a length in milliseconds."""
    ms = _amount(value)
    return None if ms is None or ms < 0 or ms > 1e12 else int(ms // 1000)


def _count(value: object) -> int | None:
    found = _amount(value)
    return int(found) if found is not None and found >= 0 and found == int(found) else None


def _percent(value: object) -> float | None:
    found = _amount(value)
    return None if found is None or found < 0 else min(round(found, 1), 100.0)


def _day(value: object) -> str | None:
    return value if isinstance(value, str) and _DAY.fullmatch(value) else None


def _flag(value: object) -> bool | None:
    return value if isinstance(value, bool) else None


_DECISION_WORDS: Final = {
    "directplay": "direct play",
    "copy": "direct stream",
    "transcode": "transcode",
}


def _decision(item: Mapping[str, Any]) -> str | None:
    """One phrase for how the stream is played, as Tautulli says it: transcode if either track is
    transcoded, else direct stream if either is copied, else direct play."""
    both = {_DECISION_WORDS.get(str(item.get(k))) for k in ("video_decision", "audio_decision")}
    if "transcode" in both or item.get("is_transcode") is True:
        return "transcode"
    if "direct stream" in both:
        return "direct stream"
    return "direct play" if "direct play" in both else None


def _decision_word(value: object) -> str | None:
    return word(_DECISION_WORDS.get(str(value)), max_length=20)


def _urls_of(item: Mapping[str, Any]) -> list[str]:
    """The addresses a record holds and the tools never return: an avatar, a poster."""
    user = item.get("user")
    inner = user if isinstance(user, dict) else {}
    found = [
        item.get(name)
        for name in ("user_thumb", "user_avatar_url", "thumb_path", "poster_url", "thumb_url")
    ] + [inner.get(name) for name in ("thumb_url", "avatar_url")]
    return [v for v in found if isinstance(v, str) and v]


def _read(url: str) -> list[masker.Literal]:
    """What an address that is never returned holds that must stay hidden (a token in its
    query). A path with no scheme is read as a path on a made-up host."""
    whole_url = url if "://" in url else f"http://x{'' if url.startswith('/') else '/'}{url}"
    return list(url_literals(whole_url))


def _calls_declared(rows: Sequence[Mapping[str, Any]], names: Sequence[object]) -> masker.Declared:
    """What a call read and declares sensitive: its users' display names (shown or hidden by the
    setting, see :func:`declare`), the credentials in the avatar and poster addresses it does not
    return, and the client address a violation records and never returns (an address is hidden by
    its shape too)."""
    declare(ValueKind.DISPLAY_NAME, names)
    found: set[masker.Literal] = set()
    for row in rows:
        for url in _urls_of(row):
            found.update(_read(url))
        data = row.get("data")
        ip = data.get("ipAddress") if isinstance(data, dict) else None
        if isinstance(ip, str) and ip.strip():
            found.add(masker.Literal(ip, masker.Category.ADDRESS))
    held = declared_names()
    if held is not None:
        found.update(held.literals)
    return masker.Declared(tuple(sorted(found, key=lambda lit: (lit.value, lit.category))))


def _user_names(rows: list[dict[str, Any]]) -> list[object]:
    out: list[object] = []
    for row in rows:
        user = row.get("user")
        out.append(user.get("username") if isinstance(user, dict) else row.get("username"))
    return out


class CursorPage(ToolOutput):
    """A page of a list that Tracearr pages by cursor: it has no total."""

    instance: str
    returned: int
    truncated: bool = Field(description="True if Tracearr has more, from next_cursor")
    next_cursor: str | None = Field(description="Pass as cursor to read the page after this one")

    def first(self, count: int) -> Self:
        # What was cut off is not what next_cursor leads to, so no cursor is given.
        return super().first(count).model_copy(update={"next_cursor": None})


# --- tracearr_status ------------------------------------------------------------------------------


_SERVER_ID: Final = "Tracearr's id for the media server, the same in every Tracearr tool"
_RATING_KEY: Final = (
    "The media server's own id of the item: a Plex rating key (plex_item), or a Jellyfin or Emby "
    "item id (jellyfin_item, emby_item), by server_type. The id the server gave the item when it "
    "was played: an item removed and added again has another"
)
_GRANDPARENT_KEY: Final = (
    "The media server's id of the show for an episode (the artist for a track), as rating_key"
)


class Server(ToolItem):
    server_id: str | None = Field(description=_SERVER_ID)
    name: str | None = Field(description="The media server's name in Tracearr")
    type: str | None = Field(description="plex, jellyfin or emby")
    status: str | None = Field(description="up, down or unknown, from Tracearr's own checks")
    reason: str | None = Field(description="Why Tracearr thinks it is down, if it does")
    historical: bool | None = Field(description="True for a server kept only for its history")
    active_streams: int | None = Field(
        description="Streams Tracearr counts on it now. Empty unless the status is up: a server "
        "that is down keeps its last count in Tracearr, which is stale"
    )
    version: str | None = Field(description="The media server's version")


class Status(ToolOutput):
    instance: str
    version: str | None = Field(description="Tracearr's version")
    server_count: int
    down_count: int
    servers: list[Server]
    more_servers: bool

    def text(self) -> str:
        lines = [
            f"{KIND} {self.instance}: version {self.version or 'unknown'}, "
            f"{self.server_count} media servers ({self.down_count} down)"
        ]
        for s in self.servers:
            streams = f", {s.active_streams} streams" if s.active_streams else ""
            lines.append(f"{s.name or '?'} ({s.type or '?'}): {s.status or '?'}{streams}")
        return "\n".join(lines)


def _server(item: Mapping[str, Any], declared: masker.Declared) -> Server:
    return Server(
        server_id=_identity(item.get("server_id")),
        name=text(KIND, "server.name", item.get("server_name"), max_length=100, declared=declared),
        type=word(item.get("server_type"), max_length=20),
        status=word(item.get("status"), max_length=20),
        reason=text(KIND, "server.reason", item.get("reason"), max_length=200, declared=declared),
        historical=_flag(item.get("historical")),
        active_streams=_count(item.get("active_streams")) if item.get("status") == "up" else None,
        version=clean_version(item.get("version")),
    )


def _servers(value: object, instance: str) -> tuple[list[dict[str, Any]], str | None]:
    found = as_dict(value, KIND, instance)
    rows = [r for r in as_list(found.get("data"), KIND, instance) if isinstance(r, dict)]
    return rows, clean_version(found.get("tracearr_version"))


async def probe(client: ServiceClient) -> Probe:
    try:
        value = await get_json(client, "servers")
    except ServiceError as error:
        raise _clear(error) from None
    rows, version = _servers(value, client.instance)
    live = [r for r in rows if r.get("historical") is not True]
    down = sum(1 for r in live if r.get("status") == "down")
    note = f"{down} of {len(live)} media servers are down" if down else None
    return Probe(version=version, note=note)


async def status(context: ToolContext, arguments: InstanceInput) -> Status:
    instance = choose_instance(context, KIND, arguments.instance)
    rows, version = _servers(await _get(context, instance, "servers"), instance)
    declared = _calls_declared([], [])
    live = [r for r in rows if r.get("historical") is not True]
    return Status(
        instance=instance,
        version=version,
        server_count=len(rows),
        down_count=sum(1 for r in live if r.get("status") == "down"),
        servers=[_server(r, declared) for r in rows[:MAX_SERVERS]],
        more_servers=len(rows) > MAX_SERVERS,
    )


# --- tracearr_streams ----------------------------------------------------------------------------


class Session(ToolItem):
    user: str | None = Field(description="The user's display name in Tracearr")
    title: str | None
    show: str | None = Field(description="The show for an episode, the artist for a track")
    media_type: str | None
    state: str | None = Field(description="playing or paused")
    progress_percent: float | None
    transcode_decision: str | None = Field(description="direct play, direct stream or transcode")
    video_decision: str | None
    audio_decision: str | None
    transcode_reasons: list[str] = Field(
        description="Why the media server transcodes, in its own words. Empty for a transcode "
        "whose media server gave none (the text then says no reason given)"
    )
    source_resolution: str | None = Field(description="The file's resolution, such as 1080p")
    product: str | None = Field(description="The app playing it")
    device: str | None = Field(description="The device's name, hidden unless Masking shows it")
    bandwidth_kbps: int | None
    live: bool | None = Field(description="True for live TV")
    server: str | None
    server_type: str | None
    server_id: str | None = Field(description=_SERVER_ID)
    rating_key: str | None = Field(description=_RATING_KEY)
    grandparent_rating_key: str | None = Field(description=_GRANDPARENT_KEY)


class Streams(ToolOutput):
    instance: str
    stream_count: int
    direct_play: int | None
    direct_stream: int | None
    transcode: int | None
    total_bandwidth_kbps: int | None = Field(
        description="The bitrates of the streams that reported one, added up, of all the "
        "streams and not only those shown. A stream with no bitrate adds nothing: see "
        "streams_without_bitrate"
    )
    streams_without_bitrate: int = Field(
        description="Streams (of all) that reported no bitrate, so the total leaves them out"
    )
    sessions: list[Session]
    more_sessions: bool

    def text(self) -> str:
        lines = [
            f"{KIND} {self.instance}: {self.stream_count} streams "
            f"({self.direct_play or 0} direct play, {self.direct_stream or 0} direct stream, "
            f"{self.transcode or 0} transcode)"
        ]
        if self.streams_without_bitrate:
            lines[0] += f"; {self.streams_without_bitrate} reported no bitrate"
        for s in self.sessions:
            what = f"{s.show} - {s.title}" if s.show else (s.title or "(unknown)")
            progress = (
                "live"
                if s.live
                else f"{s.progress_percent if s.progress_percent is not None else '?'}%"
            )
            if s.transcode_reasons:
                why = f"; {', '.join(s.transcode_reasons)}"
            else:
                why = "; no reason given" if s.transcode_decision == "transcode" else ""
            lines.append(
                f"{s.user or '?'}: {what} ({s.state or '?'}, {progress}, "
                f"{s.transcode_decision or '?'}{why})"
            )
        return "\n".join(lines)


def _reasons(info: object, declared: masker.Declared) -> list[str]:
    found = info.get("reasons") if isinstance(info, dict) else None
    if not isinstance(found, list):
        return []
    shown = (
        text(KIND, "session.transcode_reason", r, max_length=100, declared=declared)
        for r in found[:5]
    )
    return [s for s in shown if s is not None]


def _show(item: Mapping[str, Any], media_type: str | None) -> object:
    if media_type == "track":
        return item.get("artist_name")
    return item.get("show_title") if media_type == "episode" else None


def _session(item: Mapping[str, Any], declared: masker.Declared) -> Session:
    media_type = plain_word(item.get("media_type"), max_length=20)
    duration = _amount(item.get("duration_ms"))
    progress = _amount(item.get("progress_ms"))
    percent = (
        _percent(progress * 100 / duration)
        if progress is not None and duration is not None and duration > 0
        else None
    )
    return Session(
        user=text(KIND, "session.user", item.get("username"), max_length=100, declared=declared),
        title=text(KIND, "session.title", item.get("media_title"), declared=declared),
        show=text(KIND, "session.show", _show(item, media_type), declared=declared),
        media_type=word(media_type, max_length=20),
        state=word(item.get("state"), max_length=20),
        progress_percent=None if media_type == "live" else percent,
        transcode_decision=_decision(item),
        video_decision=_decision_word(item.get("video_decision")),
        audio_decision=_decision_word(item.get("audio_decision")),
        transcode_reasons=_reasons(item.get("transcode_info"), declared),
        source_resolution=word(item.get("resolution"), max_length=20),
        product=text(
            KIND, "session.product", item.get("product"), max_length=100, declared=declared
        ),
        device=device_text(
            KIND, "session.device", item.get("player"), max_length=100, declared=declared
        ),
        bandwidth_kbps=_count(item.get("bitrate")),
        live=None if media_type is None else media_type == "live",
        server=text(
            KIND, "session.server", item.get("server_name"), max_length=100, declared=declared
        ),
        server_type=word(item.get("server_type"), max_length=20),
        server_id=_identity(item.get("server_id")),
        rating_key=library_item_key(item.get("rating_key")),
        grandparent_rating_key=library_item_key(item.get("grandparent_rating_key")),
    )


async def streams(context: ToolContext, arguments: InstanceInput) -> Streams:
    instance = choose_instance(context, KIND, arguments.instance)
    found = as_dict(await _get(context, instance, "streams"), KIND, instance)
    if "data" not in found:
        raise unexpected(KIND, instance)
    items = [i for i in as_list(found["data"], KIND, instance) if isinstance(i, dict)]
    summary = found.get("summary")
    counts = summary if isinstance(summary, dict) else {}
    declared = _calls_declared(items, _user_names(items))
    total = _count(counts.get("total"))
    rates = [b for b in (_count(i.get("bitrate")) for i in items) if b is not None]
    return Streams(
        instance=instance,
        stream_count=total if total is not None else len(items),
        direct_play=_count(counts.get("direct_plays")),
        direct_stream=_count(counts.get("direct_streams")),
        transcode=_count(counts.get("transcodes")),
        total_bandwidth_kbps=sum(rates) if rates or not items else None,
        streams_without_bitrate=len(items) - len(rates),
        sessions=[_session(i, declared) for i in items[:MAX_SESSIONS]],
        more_sessions=len(items) > MAX_SESSIONS,
    )


# --- tracearr_history ----------------------------------------------------------------------------


class Media(StrEnum):
    MOVIE = "movie"
    EPISODE = "episode"
    TRACK = "track"
    LIVE = "live"


_RatingKeyText = Annotated[str, Field(pattern=r"^[A-Za-z0-9_-]{1,64}$", max_length=64)]


class HistoryInput(PageInput):
    media_type: Media | None = Field(default=None, description="Only plays of this media type")
    watched: bool | None = Field(
        default=None,
        description="True for plays to the watched mark, false for those of 2 minutes or more "
        "that did not reach it",
    )
    since: str | None = _moment("Only plays from then on: a date (UTC) or an ISO 8601 time")
    until: str | None = _moment("Only plays up to then")
    user_id: str | None = _user_id()
    imdb_id: str | None = Field(default=None, pattern=r"^tt[0-9]{1,10}$", max_length=12)
    tmdb_id: int | None = Field(default=None, ge=1, le=2_000_000_000)
    tvdb_id: int | None = Field(default=None, ge=1, le=2_000_000_000)
    rating_key: RatingKeyNumber | _RatingKeyText | None = Field(
        default=None,
        description="Only plays of the item with this media server id, as a Plex, Jellyfin or "
        "Emby tool or Seerr gives it. It finds a play Tracearr could not match to a title, too. "
        "Add server_id: two servers can give one id to different items",
    )
    server_id: str | None = _user_id(
        "A Tracearr server_id, from tracearr_status or an earlier result"
    )
    person: PersonCode | None = Field(default=None, description=_PERSON_FILTER)

    @model_validator(mode="after")
    def _one_user(self) -> Self:
        _one_of_user_and_person(self.user_id, self.person)
        return self


class Play(ToolItem):
    started: str | None
    stopped: str | None
    play_seconds: int | None = Field(description="Time played, pauses left out")
    user: str | None = Field(description="The user's display name in Tracearr")
    user_id: str | None = Field(description="Tracearr's id for the user, to filter by")
    person: str | None = Field(description=_PERSON)
    title: str | None
    show: str | None = Field(description="The show for an episode, the artist for a track")
    media_type: str | None
    year: int | None
    season: int | None
    episode: int | None
    percent_complete: float | None
    watched: bool | None = Field(description="True if it was played to Tracearr's watched mark")
    transcode_decision: str | None
    product: str | None
    device: str | None = Field(description="The device's name, hidden unless Masking shows it")
    live: bool | None = Field(description="True if the play was live TV")
    server: str | None
    server_type: str | None
    server_id: str | None = Field(description=_SERVER_ID)
    rating_key: str | None = Field(description=_RATING_KEY)
    grandparent_rating_key: str | None = Field(description=_GRANDPARENT_KEY)
    imdb_id: str | None
    tmdb_id: int | None
    tvdb_id: int | None


class History(CursorPage):
    items_field = "items"

    items: list[Play]
    person_note: str | None = Field(description=_PERSON_NOTE)

    def text(self) -> str:
        more = "; more follows" if self.truncated else ""
        lines = [f"{KIND} {self.instance}: {self.returned} plays{more}"]
        if self.person_note:
            lines.append(self.person_note)
        for p in self.items:
            how = (
                "live"
                if p.live
                else f"{p.percent_complete if p.percent_complete is not None else '?'}%"
            )
            title = f"{p.show} - {p.title}" if p.show else (p.title or "(unknown)")
            lines.append(f"{p.started or '?'}: {p.user or '?'} played {title} ({how})")
        return "\n".join(lines)


def _person_of(user: Mapping[str, Any], people: Mapping[str, str] | None) -> str | None:
    key = _identity(user.get("server_user_id"))
    return None if people is None or key is None else people.get(key)


def _imdb(value: object) -> str | None:
    return word(value, max_length=12) if isinstance(value, str) and value[:2] == "tt" else None


def _play(
    item: Mapping[str, Any], declared: masker.Declared, people: Mapping[str, str] | None = None
) -> Play:
    media_type = plain_word(item.get("media_type"), max_length=20)
    numbered = media_type == "episode"
    user = item.get("user")
    inner = user if isinstance(user, dict) else {}
    return Play(
        started=when(item.get("started_at")),
        stopped=when(item.get("stopped_at")),
        play_seconds=_seconds(item.get("duration_ms")),
        user=text(KIND, "play.user", inner.get("username"), max_length=100, declared=declared),
        user_id=_identity(inner.get("id")),
        person=_person_of(inner, people),
        title=text(KIND, "play.title", item.get("media_title"), declared=declared),
        show=text(KIND, "play.show", _show(item, media_type), declared=declared),
        media_type=word(media_type, max_length=20),
        year=_count(item.get("year")),
        season=_count(item.get("season_number")) if numbered else None,
        episode=_count(item.get("episode_number")) if numbered else None,
        percent_complete=None if media_type == "live" else _percent(item.get("percent_complete")),
        watched=None if media_type == "live" else _flag(item.get("watched")),
        transcode_decision=_decision(item),
        product=text(KIND, "play.product", item.get("product"), max_length=100, declared=declared),
        device=device_text(
            KIND, "play.device", item.get("player"), max_length=100, declared=declared
        ),
        live=None if media_type is None else media_type == "live",
        server=text(
            KIND, "play.server", item.get("server_name"), max_length=100, declared=declared
        ),
        server_type=word(item.get("server_type"), max_length=20),
        server_id=_identity(item.get("server_id")),
        rating_key=library_item_key(item.get("rating_key")),
        grandparent_rating_key=library_item_key(item.get("grandparent_rating_key")),
        imdb_id=_imdb(item.get("imdb_id")),
        tmdb_id=_count(item.get("tmdb_id")),
        tvdb_id=_count(item.get("tvdb_id")),
    )


async def history(context: ToolContext, arguments: HistoryInput) -> History:
    instance = choose_instance(context, KIND, arguments.instance)
    query = _query(arguments)
    filters: dict[str, str | int | None] = {
        "media_type": None if arguments.media_type is None else arguments.media_type.value,
        "watched": None if arguments.watched is None else str(arguments.watched).lower(),
        "since": arguments.since,
        "until": _end_of(arguments.until),
        "user_id": arguments.user_id,
        "imdb_id": arguments.imdb_id,
        "tmdb_id": arguments.tmdb_id,
        "tvdb_id": arguments.tvdb_id,
        "rating_key": None if arguments.rating_key is None else str(arguments.rating_key),
        "server_id": arguments.server_id,
    }
    if arguments.person is not None:
        filters["user_id"] = await _person_user(context, instance, arguments.person)
    query.update({k: v for k, v in filters.items() if v is not None})
    rows, cursor = _rows(await _get(context, instance, "history", query=query), instance)
    declared = _calls_declared(rows, _user_names(rows))
    people, note = await _people(context, instance, rows)
    plays = [_play(r, declared, people) for r in rows]
    return History(
        instance=instance,
        person_note=note,
        returned=len(plays),
        truncated=cursor is not None,
        next_cursor=cursor,
        items=plays,
    )


# --- tracearr_watched ----------------------------------------------------------------------------


class View(StrEnum):
    WATCHED = "watched"
    TOP = "top"


class TitleType(StrEnum):
    MOVIE = "movie"
    SHOW = "show"
    EPISODE = "episode"


class State(StrEnum):
    WATCHED = "watched"
    PARTIAL = "partial"


class Sort(StrEnum):
    PLAYS = "plays"
    WATCH_TIME = "watch_time"
    VIEWERS = "viewers"


class WatchedInput(PageInput):
    view: View = Field(
        default=View.WATCHED,
        description="watched: the titles that have been watched (or started). "
        "top: the most played titles of the last days",
    )
    media_type: TitleType = Field(
        default=TitleType.MOVIE, description="episode is for the watched view only"
    )
    min_state: State | None = Field(
        default=None, description="Watched view: partial also lists titles started, not finished"
    )
    user_id: str | None = _user_id("Watched view: only what this Tracearr user watched")
    person: PersonCode | None = Field(default=None, description="Watched view: " + _PERSON_FILTER)
    days: int | None = Field(
        default=None, ge=1, le=365, description="Top view: the last this many days (default 30)"
    )
    sort: Sort | None = Field(
        default=None, description="Top view: rank by plays (default), watch_time or viewers"
    )

    @model_validator(mode="after")
    def _fits_its_view(self) -> Self:
        top = self.view is View.TOP
        if top and (
            self.min_state is not None or self.user_id is not None or self.person is not None
        ):
            raise ValueError("min_state, user_id and person are for the watched view only")
        _one_of_user_and_person(self.user_id, self.person)
        if not top and (self.days is not None or self.sort is not None):
            raise ValueError("days and sort are for the top view only")
        if top and self.media_type is TitleType.EPISODE:
            raise ValueError("the top view lists movies or shows")
        return self


class Title(ToolItem):
    title: str | None
    show: str | None = Field(description="The show of an episode")
    media_type: str | None
    year: int | None
    season: int | None
    episode: int | None
    imdb_id: str | None
    tmdb_id: int | None
    tvdb_id: int | None
    watched_state: str | None = Field(description="watched or partial (watched view)")
    plays: int | None
    last_watched: str | None = Field(description="The last UTC day with activity")
    episodes_watched: int | None = Field(description="For a show: distinct episodes watched")
    episode_count: int | None = Field(description="For a show: episodes on the server")
    watch_seconds: int | None = Field(description="Top view: time watched in the window")
    viewers: int | None = Field(description="Top view: people with a play in the window")


class Watched(CursorPage):
    items_field = "items"

    view: str
    items: list[Title]

    def text(self) -> str:
        more = "; more follows" if self.truncated else ""
        lines = [f"{KIND} {self.instance}: {self.returned} titles ({self.view}){more}"]
        for t in self.items:
            what = f"{t.show} - {t.title}" if t.show else (t.title or "(unknown)")
            lines.append(
                f"{what}: {t.plays if t.plays is not None else '?'} plays, "
                f"last {t.last_watched or '?'}"
            )
        return "\n".join(lines)


def _title(item: Mapping[str, Any], declared: masker.Declared) -> Title:
    watch = _seconds(item.get("watch_time_ms"))
    return Title(
        title=text(KIND, "title.title", item.get("title"), declared=declared),
        show=text(KIND, "title.show", item.get("show_title"), declared=declared),
        media_type=word(item.get("media_type"), max_length=20),
        year=_count(item.get("year")),
        season=_count(item.get("season_number")),
        episode=_count(item.get("episode_number")),
        imdb_id=_imdb(item.get("imdb_id")),
        tmdb_id=_count(item.get("tmdb_id")),
        tvdb_id=_count(item.get("tvdb_id")),
        watched_state=word(item.get("watched_state"), max_length=20),
        plays=_count(item.get("plays")),
        last_watched=_day(item.get("last_watched_day")),
        episodes_watched=_count(item.get("episodes_watched")),
        episode_count=_count(item.get("episode_count")),
        watch_seconds=watch,
        viewers=_count(item.get("unique_users")),
    )


async def watched(context: ToolContext, arguments: WatchedInput) -> Watched:
    instance = choose_instance(context, KIND, arguments.instance)
    query = _query(arguments)
    query["media_type"] = arguments.media_type.value
    top = arguments.view is View.TOP
    if top:
        query["days"] = arguments.days if arguments.days is not None else 30
        query["sort"] = (arguments.sort or Sort.PLAYS).value
    else:
        if arguments.min_state is not None:
            query["min_state"] = arguments.min_state.value
        if arguments.user_id is not None:
            query["user_id"] = arguments.user_id
        if arguments.person is not None:
            query["user_id"] = await _person_user(context, instance, arguments.person)
    rows, cursor = _rows(
        await _get(context, instance, "top" if top else "watched", query=query), instance
    )
    declared = _calls_declared([], [])
    titles = [_title(r, declared) for r in rows]
    return Watched(
        instance=instance,
        view=arguments.view.value,
        returned=len(titles),
        truncated=cursor is not None,
        next_cursor=cursor,
        items=titles,
    )


# --- tracearr_violations -------------------------------------------------------------------------

# What each condition field a rule can test measures, in MCParr's words, and what its limit is.
# The fields are the closed list in Tracearr's ``conditions.ts``; one it adds later is shown as
# "another condition". A phrase says what is measured and in which unit and never judges it: whether
# a rule is negated, or tests for the lack of a thing, only the operator and the limit tell.
_COUNT: Final = "count"
_NUMBER: Final = "number"
_YES_NO: Final = "yes or no"
_HIDDEN: Final = "hidden"
_CODEC: Final = "codec"

# Words Tracearr offers as a limit, from its fixed lists in ``conditions.ts``, ``resolution.ts``
# and ``dynamicRange.ts``. A limit that is not one of them is not shown.
_RESOLUTIONS: Final = frozenset({"8K", "4K", "1440p", "1080p", "720p", "480p", "SD", "unknown"})
_WORDS: Final = {
    "codec": frozenset(
        {"h264", "h265", "hevc", "avc", "av1", "vp8", "vp9", "mpeg2video", "mpeg4", "vc1", "wmv3"}
    ),
    "transcoding": frozenset({"video", "audio", "video_or_audio", "neither"}),
    "resolution": _RESOLUTIONS,
    "range": frozenset({"sdr", "hdr", "hdr10", "hdr10+", "hlg", "dolby vision"}),
    "device": frozenset({"mobile", "tablet", "tv", "desktop", "browser", "unknown"}),
    "platform": frozenset(
        {
            "ios",
            "android",
            "windows",
            "macos",
            "linux",
            "tvos",
            "androidtv",
            "roku",
            "webos",
            "tizen",
            "unknown",
        }
    ),
    "media": frozenset({"movie", "episode", "track", "photo", "live", "trailer"}),
    "item": frozenset({"movie", "show", "season", "episode", "artist", "album", "track", "photo"}),
}
# Words Tracearr records as what it measured, beside the limits above.
_MEASURED: Final = {"transcoding": frozenset({"transcoding", "direct", "unknown"})}

# field: (what is measured, the kind of its limit and value)
_KINDS: Final[dict[str, tuple[str, str]]] = {
    "concurrent_streams": (
        "the user's streams playing at the same time, this one counted",
        _COUNT,
    ),
    "active_session_distance_km": (
        "the longest distance in km from this stream to the user's other active streams",
        _NUMBER,
    ),
    "travel_speed_kmh": (
        "the speed in km/h that the distance and time since the user's previous stream imply",
        _NUMBER,
    ),
    "unique_ips_in_window": (
        "how many different networks the user streamed from in the rule's time window",
        _COUNT,
    ),
    "unique_devices_in_window": (
        "how many different devices the user streamed from in the rule's time window",
        _COUNT,
    ),
    "inactive_days": ("the days since the account's last activity", _COUNT),
    "downloads_in_window": ("the user's downloads in the rule's time window", _COUNT),
    "download_bytes_in_window": (
        "the user's downloads in the rule's time window, in GiB (1024 x 1024 x 1024 bytes, "
        "not bytes)",
        _NUMBER,
    ),
    "current_pause_minutes": ("the minutes this stream has been paused now", _NUMBER),
    "total_pause_minutes": ("the minutes this stream has been paused in all", _NUMBER),
    "source_resolution": ("the resolution of the source video", "resolution"),
    "output_resolution": ("the resolution of the video as sent", "resolution"),
    "source_dynamic_range": ("the dynamic range of the source video", "range"),
    "source_video_codec": ("the codec of the source video", _CODEC),
    "is_transcoding": ("which parts of the stream the media server transcodes", "transcoding"),
    "is_transcode_downgrade": (
        "whether the stream is transcoded to a lower resolution than the source",
        _YES_NO,
    ),
    "is_subtitle_burn_in": (
        "whether subtitles are burned into the video as it is sent",
        _YES_NO,
    ),
    "source_bitrate_mbps": ("the bitrate of the source in Mbps", _NUMBER),
    "user_id": ("which user", _HIDDEN),
    "trust_score": ("the trust score Tracearr holds for the user", _NUMBER),
    "account_age_days": ("the days since the account was created", _COUNT),
    "device_type": ("the type of device playing", "device"),
    "client_name": ("the name of the app playing", _HIDDEN),
    "platform": ("the platform of the device playing", "platform"),
    "is_local_network": (
        "whether the stream's address is on a private network",
        _YES_NO,
    ),
    "country": ("the country the stream's address is placed in", _HIDDEN),
    "ip_in_range": ("which address range the stream's address is in", _HIDDEN),
    "server_id": ("which media server", _HIDDEN),
    "media_type": ("the type of media playing", "media"),
    "season_number": ("the season number of the episode", _COUNT),
    "episode_number": ("the episode number of the episode", _COUNT),
    "library_item_type": ("the type of the library item", "item"),
    "library_name": ("which library", _HIDDEN),
    "resolution_after": ("the resolution of a library item after a sync", "resolution"),
    "dynamic_range_after": ("the dynamic range of a library item after a sync", "range"),
    "video_codec_after": ("the video codec of a library item after a sync", _CODEC),
    "audio_channels_after": ("the audio channels of a library item after a sync", _COUNT),
    "file_size_after": (
        "the file size of a library item after a sync, in GiB (1024 x 1024 x 1024 bytes)",
        _NUMBER,
    ),
}
_UNKNOWN_FIELD: Final = "a condition this MCParr does not know"
_OPERATORS: Final = {
    "eq": "equals",
    "neq": "does not equal",
    "gt": "is greater than",
    "gte": "is at least",
    "lt": "is less than",
    "lte": "is at most",
    "in": "is one of",
    "not_in": "is none of",
    "contains": "contains",
    "not_contains": "does not contain",
}
MAX_CONDITIONS: Final = 10
MAX_ACTIONS: Final = 20


class Severity(StrEnum):
    LOW = "low"
    WARNING = "warning"
    HIGH = "high"


class ViolationsInput(PageInput):
    violation_id: str | None = Field(
        default=None,
        pattern=_UUID,
        max_length=36,
        description="One violation, with the actions Tracearr took; no other argument",
    )
    severity: Severity | None = None
    acknowledged: bool | None = Field(
        default=None, description="True for those an owner acknowledged, false for the rest"
    )
    since: str | None = _moment("Only violations from then on: a date (UTC) or an ISO 8601 time")
    until: str | None = _moment("Only violations up to then")
    user_id: str | None = _user_id()
    person: PersonCode | None = Field(default=None, description=_PERSON_FILTER)

    @model_validator(mode="after")
    def _one_or_a_list(self) -> Self:
        if self.violation_id is not None and (
            self.severity is not None
            or self.acknowledged is not None
            or self.since is not None
            or self.until is not None
            or self.user_id is not None
            or self.person is not None
            or self.cursor is not None
            or "limit" in self.model_fields_set
        ):
            raise ValueError("violation_id takes no other argument but instance")
        _one_of_user_and_person(self.user_id, self.person)
        return self


class Condition(ToolItem):
    tested: str = Field(description="What the rule measured, with its unit")
    operator: str | None = Field(description="How the measure was compared with the limit")
    limit: str | None = Field(
        description="The rule's limit: a number, yes or no, or one of Tracearr's fixed words. "
        "Empty for a user, country, address range, app, library or media server"
    )
    measured: str | None = Field(description="What Tracearr measured, in the same terms")
    sentence: str = Field(
        description="The condition as the rule's owner set it. It states a test, not a finding: "
        "it can be a test for what is absent or false"
    )


class Action(ToolItem):
    type: str | None = Field(description="What Tracearr did, such as stop_stream")
    success: bool | None
    skipped: bool | None
    skip_reason: str | None = Field(description="Why it was skipped: Tracearr's reason code")
    executed: str | None


class Violation(ToolItem):
    id: str | None
    severity: str | None
    created: str | None
    acknowledged: bool
    acknowledged_at: str | None
    user: str | None = Field(description="The user's display name in Tracearr")
    user_id: str | None
    person: str | None = Field(description=_PERSON)
    rule: str | None = Field(description="The rule's name, as the owner wrote it")
    conditions: list[Condition] = Field(
        description="The rule's conditions that Tracearr recorded as met, each as a test "
        "(what was measured, how it was compared, the limit). Empty if Tracearr recorded "
        "none (older violations)"
    )
    server: str | None
    server_type: str | None
    actions: list[Action] | None = Field(description="Only for one violation (violation_id)")


class Violations(CursorPage):
    items_field = "items"

    items: list[Violation]
    person_note: str | None = Field(description=_PERSON_NOTE)

    def text(self) -> str:
        more = "; more follows" if self.truncated else ""
        lines = [f"{KIND} {self.instance}: {self.returned} violations{more}"]
        if self.person_note:
            lines.append(self.person_note)
        for v in self.items:
            hit = "; ".join(c.sentence for c in v.conditions) or "no conditions recorded"
            lines.append(
                f"{v.created or '?'}: {v.user or '?'}, rule {v.rule or '?'} "
                f"({v.severity or '?'}): {hit}"
            )
        return "\n".join(lines)


def _number_text(value: object) -> str | None:
    found = number(value)
    if found is None or abs(found) >= 1e15:
        return None
    return str(int(found)) if found == int(found) else f"{round(found, 2):g}"


def _one_value(kind: str, value: object, *, measured: bool) -> str | None:
    """One limit or measured value as text, if it is something that names no place, address,
    person or library: a number, a yes or no, or a word from a fixed list."""
    if kind in (_COUNT, _NUMBER):
        return _number_text(value)
    if isinstance(value, bool):
        if kind not in (_YES_NO, "transcoding"):
            return None
        return "yes" if value else "no"
    if kind == _YES_NO or not isinstance(value, str):
        return None
    allowed = _WORDS.get(kind, frozenset())
    if measured:
        allowed = allowed | _MEASURED.get(kind, frozenset())
    exact = {w.lower(): w for w in allowed}.get(value.lower())
    return None if exact is None else masker.mask_held(exact.replace("_", " "))


def _value_text(kind: str, value: object, *, measured: bool = False) -> str | None:
    if kind == _HIDDEN:
        return None
    if not isinstance(value, list):
        return _one_value(kind, value, measured=measured)
    if measured or not 0 < len(value) <= MAX_CONDITIONS:
        return None
    shown = [_one_value(kind, v, measured=False) for v in value]
    return None if None in shown else ", ".join(s for s in shown if s is not None)


def _sentence(tested: str, operator: str | None, limit: str | None, measured: str | None) -> str:
    how = operator or "is tested against"
    what = limit if limit is not None else "a value MCParr does not show"
    seen = f" (measured: {measured})" if measured is not None else ""
    return f"{tested} {how} {what}{seen}"


def condition(entry: Mapping[str, Any]) -> Condition:
    """One recorded condition as the test it was: what was measured, the operator in words and the
    limit, never a verdict. A field MCParr does not know, or a value that names a place, an
    address, a person or a library, gives its words and no value."""
    field = entry.get("field")
    known = _KINDS.get(field) if isinstance(field, str) else None
    tested, kind = known if known is not None else (_UNKNOWN_FIELD, _HIDDEN)
    operator = entry.get("operator")
    how = _OPERATORS.get(operator) if isinstance(operator, str) else None
    limit = _value_text(kind, entry.get("threshold"))
    measured = _value_text(kind, entry.get("actual"), measured=True)
    return Condition(
        tested=tested,
        operator=how,
        limit=limit,
        measured=measured,
        sentence=_sentence(tested, how, limit, measured),
    )


def _conditions(data: object) -> list[Condition]:
    """The conditions of ``data.evidence`` that Tracearr recorded as met."""
    evidence = data.get("evidence") if isinstance(data, dict) else None
    found: list[Condition] = []
    for group in evidence[:20] if isinstance(evidence, list) else []:
        entries = group.get("conditions") if isinstance(group, dict) else None
        for entry in entries[:20] if isinstance(entries, list) else []:
            if isinstance(entry, dict) and entry.get("matched") is True:
                found.append(condition(entry))
    return found[:MAX_CONDITIONS]


def _action(item: Mapping[str, Any], declared: masker.Declared) -> Action:
    return Action(
        type=word(item.get("type"), max_length=40),
        success=_flag(item.get("success")),
        skipped=_flag(item.get("skipped")),
        skip_reason=text(
            KIND, "action.skip_reason", item.get("skip_reason"), max_length=200, declared=declared
        ),
        executed=when(item.get("executed_at")),
    )


def _violation(
    item: Mapping[str, Any], declared: masker.Declared, people: Mapping[str, str] | None = None
) -> Violation:
    user = item.get("user")
    inner = user if isinstance(user, dict) else {}
    rule = item.get("rule")
    named = rule.get("name") if isinstance(rule, dict) else None
    server = item.get("server")
    where = server if isinstance(server, dict) else {}
    acted = item.get("actions")
    return Violation(
        id=_identity(item.get("id")),
        severity=word(item.get("severity"), max_length=20),
        created=when(item.get("created_at")),
        acknowledged=item.get("acknowledged_at") is not None,
        acknowledged_at=when(item.get("acknowledged_at")),
        user=text(KIND, "violation.user", inner.get("username"), max_length=100, declared=declared),
        user_id=_identity(inner.get("id")),
        person=_person_of(inner, people),
        rule=text(KIND, "violation.rule", named, max_length=100, declared=declared),
        conditions=_conditions(item.get("data")),
        server=text(KIND, "violation.server", where.get("name"), max_length=100, declared=declared),
        server_type=word(where.get("type"), max_length=20),
        actions=(
            [_action(a, declared) for a in acted[:MAX_ACTIONS] if isinstance(a, dict)]
            if isinstance(acted, list)
            else None
        ),
    )


async def violations(context: ToolContext, arguments: ViolationsInput) -> Violations:
    instance = choose_instance(context, KIND, arguments.instance)
    if arguments.violation_id is not None:
        one = as_dict(
            await _get(context, instance, "violation", path={"id": arguments.violation_id}),
            KIND,
            instance,
        )
        declared = _calls_declared([one], _user_names([one]))
        people, note = await _people(context, instance, [one])
        return Violations(
            instance=instance,
            person_note=note,
            returned=1,
            truncated=False,
            next_cursor=None,
            items=[_violation(one, declared, people)],
        )
    query = _query(arguments)
    filters: dict[str, str | None] = {
        "severity": None if arguments.severity is None else arguments.severity.value,
        "acknowledged": None
        if arguments.acknowledged is None
        else str(arguments.acknowledged).lower(),
        "since": arguments.since,
        "until": _end_of(arguments.until),
        "user_id": arguments.user_id,
    }
    if arguments.person is not None:
        filters["user_id"] = await _person_user(context, instance, arguments.person)
    query.update({k: v for k, v in filters.items() if v is not None})
    rows, cursor = _rows(await _get(context, instance, "violations", query=query), instance)
    declared = _calls_declared(rows, _user_names(rows))
    people, note = await _people(context, instance, rows)
    found = [_violation(r, declared, people) for r in rows]
    return Violations(
        instance=instance,
        person_note=note,
        returned=len(found),
        truncated=cursor is not None,
        next_cursor=cursor,
        items=found,
    )


TOOLS: Final = (
    ToolSpec(
        name="tracearr_status",
        title="Tracearr status",
        description=(
            "Tracearr's version and the media servers (Plex, Jellyfin, Emby) it watches: each "
            "one's name and server_id (the id the other Tracearr tools give for a server), whether "
            "Tracearr thinks it is up or down and why, its version and how many streams it has "
            "(none is given for a server that is not up). No addresses."
        ),
        service=KIND,
        input_model=InstanceInput,
        output_model=Status,
        run=status,
        requests=("servers",),
    ),
    ToolSpec(
        name="tracearr_streams",
        title="Tracearr streams",
        description=(
            "What is playing now, as Tracearr sees it, on every media server it watches: the "
            "counts of direct play, direct stream and transcode and, for each stream, the user's "
            "display name, the title, its state and progress, how it is played and, when "
            "transcoded, the reasons the media server gives (a transcode can have none: the text "
            "says so). Each stream has the media server's own id of the item (rating_key, and "
            "grandparent_rating_key for the show) and its server_id, to find the item with "
            "plex_item, jellyfin_item or emby_item, by server_type. No addresses or locations: "
            "a device's name is hidden unless Masking shows it. A stream has no person code: "
            "Tracearr's streams carry the user's name "
            "and no user id, so use tracearr_history for who played."
        ),
        service=KIND,
        input_model=InstanceInput,
        output_model=Streams,
        run=streams,
        requests=("streams",),
    ),
    ToolSpec(
        name="tracearr_history",
        title="Tracearr history",
        description=(
            "Play history from Tracearr, newest first: when, who (display name, and person, the "
            "code that is the same in Seerr, Tautulli and the media server tools), what, for how "
            "long and how far, and how it was played. Music too (media_type "
            "track): a play is a track, with the artist as show and the artist's media server "
            "id as grandparent_rating_key, so it answers who played an artist; the album is "
            "not returned and cannot be filtered by, so for an album read the tracks' "
            "plays and pick its tracks by title. Filter by "
            "Tracearr user id (from an earlier result), person (a code from any app), media "
            "type, a time range (a date alone as until includes that day), watched or not, a TMDB, "
            "TVDB or IMDB id, or the media server's own id "
            "(rating_key with server_id). Each play has that id too, and grandparent_rating_key "
            "for the show of an episode: plex_item, jellyfin_item or emby_item takes it, by "
            "server_type, and it is there for a play Tracearr could not match to a title as "
            "well. Asked by a TMDB, TVDB or IMDB id it leaves out the plays Tracearr could not "
            "match to a title, so a count by id can be too low: ask by rating_key with server_id "
            "(the media server's id of the item, as seerr_requests and the media server tools "
            "give it) to find those too. It leaves out a play under 2 "
            "minutes that did not reach the watched mark, and trailers, so a short sample never "
            "shows. A title not in the list may be one "
            "never played since Tracearr began to record: it does not mean it was not watched. "
            "One page a call: pass next_cursor as cursor for the next, which can be empty when "
            "the last page was full. " + NOT_SHOWN_AS_PLAYED + " " + person_code.SENTENCE
        ),
        service=KIND,
        input_model=HistoryInput,
        output_model=History,
        run=history,
        requests=("history", "users"),
    ),
    ToolSpec(
        name="tracearr_watched",
        title="Tracearr watched",
        description=(
            "What has been watched, from Tracearr. This list has no media server id and no server: "
            "to follow a title to Plex, Jellyfin or Emby, or to find a play Tracearr could not "
            "match to a title, use tracearr_history, whose plays have the server's own id "
            "(rating_key) whether or not Tracearr matched them, and can be asked for by it. "
            "View watched lists the movies, shows or "
            "episodes with plays (or, with min_state partial, those started), for everyone or "
            "one Tracearr user, with their TMDB, TVDB and IMDB ids to match against Radarr and "
            "Sonarr; view top ranks movies or shows by plays, time watched or viewers over the "
            "last days. Both count only plays of 2 minutes or more, or that reached the watched "
            "mark: a shorter play that did not is left out, so a title only so played is not "
            "listed. Trailers are not counted. A movie is watched when a play reached the watched "
            "mark; a show is watched when its watched episodes number at least the episodes now "
            "in its library (an unknown count is never watched), else partial. A title absent "
            "from the list may be one never played since Tracearr began to record, or one whose "
            "plays Tracearr could not match to a title: it does not mean it was not watched. "
            "Before you call a title unwatched, look in tracearr_history too. "
            + NOT_SHOWN_AS_PLAYED
        ),
        service=KIND,
        input_model=WatchedInput,
        output_model=Watched,
        run=watched,
        requests=("watched", "top", "users"),
    ),
    ToolSpec(
        name="tracearr_violations",
        title="Tracearr violations",
        description=(
            "Rule violations Tracearr recorded, newest first: the rule's name, severity, the "
            "user's display name and each condition Tracearr recorded as met, as the test it was: "
            "what was measured, the operator in words and the limit (a number, yes or no, or one "
            "of Tracearr's fixed words), with what was measured. A condition can test for "
            "what is absent or false (is not transcoding, is not burned in), so it is not a "
            "finding about the user. A test on a user, country, address range, app, library or "
            "media server gives no value. download_bytes_in_window is in GiB. A rule on streams at "
            "once, distance or travel speed can leave out the user's streams from the same "
            "device (Tracearr's default), which its sentence does not say. With violation_id, "
            "one violation and what Tracearr did: type, success, skipped and the reason code. "
            "Never an address, a location, an error message or the raw evidence. "
            + person_code.SENTENCE
        ),
        service=KIND,
        input_model=ViolationsInput,
        output_model=Violations,
        run=violations,
        requests=("violations", "violation", "users"),
    ),
)

TRACEARR: Final = ServiceKind(
    values=frozenset(
        {
            ValueKind.ADDRESS,
            ValueKind.EMAIL,
            ValueKind.USER_NAME,
            ValueKind.DISPLAY_NAME,
            ValueKind.DEVICE_NAME,
        }
    ),
    schema=SCHEMA,
    request_list=REQUESTS,
    probe=probe,
    probe_requests=("servers",),
    headers=headers,
    tools=TOOLS,
)
