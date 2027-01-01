"""What Jellyfin and Emby share: the same questions asked of two servers that descend from one.

Each kind has its own request list, header, id pattern and tool names (``jellyfin.py``,
``emby.py``). This module holds the reads that are the same in kind and differ only in a path, the
case of a query name or an id's shape, each given by a :class:`Dialect`. A function here never
sends a request the dialect's list does not name, and the tool that calls it holds only the rules
the tool names (PRD R1).

Reading items. ``GET /Items?ids=`` and never ``GET /Items/{id}``: in Jellyfin the second can run a
full metadata refresh from the providers for a person with missing metadata
(``UserLibraryController.cs``, ``RefreshOnDemandIfNeeded``). Neither server's ``/Items`` is sent a
user: an API key has none, and the server then reads every library. Jellyfin ignores a query
parameter it does not know, so a misspelt filter gives the wrong data with a 200. Every name sent is
one the dialect's source or API description lists (each request's source is in docs/services.md,
and ``tests/test_kind_jellyfin.py`` and ``tests/test_kind_emby.py`` hold the names), and each
answer is checked against what
was asked where that is cheap: the item's id for ``ids``, the types for a type filter, the number
for a limit.

A parent id. ``parentId`` takes any id and answers with a 200: an id that is no folder lists every
library's items, and the id of a channel makes Jellyfin ask the channel plugin's remote server and
write a cache file (``ChannelManager.GetChannelItemsInternal``). So an id is sent as ``parentId``
only after the server's own list has named it: a library by the libraries' answer (channels
left out), a collection by a read by ``ids`` that says its type is a box set. A collection's
members need ``recursive=true`` as well.

Never returned: file and folder paths (an item's or a media source's ``Path``, a library's
``Locations``), addresses (``RemoteEndPoint``, a server's local and wide-area addresses), device
ids, user ids, avatars, and the activity log's ``Name``, ``Overview`` and ``ShortOverview``, which
write the user, the item and the device into a sentence. Not one of them is read into a result. A
session's ``DeviceName`` is returned as ``device``, and hidden unless the Device names setting
shows it. A user is named by the name the server gives it, as for Plex.

Live TV: a session is live if its item is a channel or a program (Jellyfin's ``TvChannel`` and
``Program`` types: ``BaseItemKind.cs`` says of ``TvChannel`` "Type is overridden"). A live session
names no progress, as ``plex_sessions`` does not.
"""

from __future__ import annotations

import re
import time
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from functools import partial
from typing import Any, Final, Literal, Self

import anyio
from pydantic import Field, PrivateAttr, create_model, field_validator

from mcparr import person_code, reasons
from mcparr.kinds.base import HeaderFunction, Probe, ProbeFunction, clean_version
from mcparr.kinds.common import (
    NO_PLAY_DATA,
    NOT_SHOWN_AS_PLAYED,
    InstanceInput,
    Paged,
    PagedInput,
    TitleIds,
    as_app_dict,
    as_dict,
    choose_instance,
    device_text,
    flag,
    fold,
    get_json,
    ids_from_provider,
    number,
    other_app,
    plain_word,
    read_rows,
    text,
    unexpected,
    when,
    whole,
    word,
)
from mcparr.kinds.servarr import OffsetInput
from mcparr.masking_policy import ValueKind
from mcparr.outbound.client import ServiceClient, ServiceError
from mcparr.outbound.rules import RequestRule
from mcparr.safety.shown import declare
from mcparr.tools.registry import (
    BadArguments,
    NotFound,
    ToolContext,
    ToolInput,
    ToolItem,
    ToolOutput,
    ToolSpec,
    UnexpectedAnswer,
)
from mcparr.words import counted

MAX_LIBRARIES: Final = 200
MAX_SESSIONS: Final = 100
MAX_TASKS: Final = 100
MAX_MEDIA: Final = 5
MAX_HISTORY: Final = 100
MAX_OFFSET: Final = 1_000_000
ACTIVITY_PAGE: Final = 200
ACTIVITY_PAGES: Final = 3
# Asked about one item, the call reads further, since most of the log is other items' stops.
ACTIVITY_PAGES_FOR_ITEM: Final = 10
IDS_PER_READ: Final = 50
CLOSE_SECONDS: Final = 5.0
TICKS_PER_SECOND: Final = 10_000_000

# What ``jellyfin_recent`` lists, and what ``stack_find`` searches: a film, an episode, an album, a
# home video; a film, a show, an album, a home video.
RECENT_TYPES: Final = ("Movie", "Episode", "MusicAlbum", "Video")
FIND_TYPES: Final = ("Movie", "Series", "MusicAlbum", "Video")
_ITEM_FIELDS: Final = "ProviderIds,MediaSources,DateCreated"


@dataclass(frozen=True)
class Dialect:
    """How one of the two servers differs: where the rest of this module asks, and in what form.

    ``param`` is the case a server's own documentation gives its query names in: Jellyfin's
    OpenAPI description writes ``startIndex`` and Emby's reference ``StartIndex``.
    """

    kind: str
    label: str
    prefix: str
    pascal: bool
    libraries_path: str
    # The list of users, which turns the activity log's user ids into names; None where the
    # server does not give that list.
    users_path: str | None
    item_id: re.Pattern[str]
    item_id_text: str
    # An id as the server writes it may be a GUID with dashes: read it without them.
    guid_ids: bool
    item_fields: str
    # The activity log's query as the server documents it, and the entry types that end a play.
    activity_fixed: Mapping[str, str]
    stop_types: Mapping[str, str | None]
    headers: HeaderFunction
    # One user by the whole number the activity log names them with (Emby's log does not use the
    # user's id), as a path with a ``{user:int}`` placeholder; None where the log names the id.
    user_path: str | None = None
    # How many days the server keeps its activity log by default; None where that is not known.
    log_days: int | None = None
    # Whether every read of ``/Items`` sends ``collapseBoxSetItems=false``. Without it, Jellyfin
    # folds the movies of a collection into one ``BoxSet`` row, for a request with no user (an API
    # key's) that asks for movies or names no type; an id or a search term already stops that.
    keep_collection_members: bool = False
    # Fields of an item that the server leaves out of an answer unless ``Fields`` names them
    # (Emby's ``ItemFields`` lists them, and a development Emby 4.10.3 sent no ``ProductionYear``
    # without it); "" where the server sends them all, as Jellyfin does.
    item_extras: str = ""
    # Where the server lists its users (the ids are all that is read) and the read of one item as
    # one user sees it, with that user's play mark: ``/Items`` with a ``userId`` query for Jellyfin,
    # ``/Users/{user}/Items`` for Emby. None where the list is not known.
    players_path: str | None = None
    played_path: str = "/Items"

    @property
    def played_in_path(self) -> bool:
        return "{user}" in self.played_path

    def param(self, name: str) -> str:
        return name[:1].upper() + name[1:] if self.pascal else name

    def path(self, tail: str) -> str:
        return f"{self.prefix}{tail}"


# --- the request list ----------------------------------------------------------------------------


def request_rules(d: Dialect) -> tuple[RequestRule, ...]:
    """The reads both servers answer. Each is a GET, and each is pinned by path and by every query
    name (PRD R1); ``/Items`` is sent as five rules, each with its own fixed query, so a tool
    that needs one cannot send another."""
    q = d.param
    slim = {
        q("enableImages"): "false",
        q("enableUserData"): "false",
        **({q("collapseBoxSetItems"): "false"} if d.keep_collection_members else {}),
    }

    library_query = frozenset(
        q(name)
        for name in ("includeItemTypes", "sortBy", "sortOrder", "parentId", "startIndex", "limit")
    )

    def named(*base: str) -> dict[str, str]:
        """The ``fields`` query of a read that projects items: its own fields, then the ones this
        server sends only when asked, or no ``fields`` at all where there are none."""
        names = [*base, *([d.item_extras] if d.item_extras else [])]
        return {q("fields"): ",".join(names)} if names else {}

    return (
        RequestRule("public", "GET", d.path("/System/Info/Public")),
        RequestRule("info", "GET", d.path("/System/Info")),
        RequestRule("libraries", "GET", d.path(d.libraries_path)),
        RequestRule(
            "recent",
            "GET",
            d.path("/Items"),
            fixed_query={
                **slim,
                q("recursive"): "true",
                q("sortBy"): "DateCreated",
                q("sortOrder"): "Descending",
                q("includeItemTypes"): ",".join(RECENT_TYPES),
                **named("DateCreated"),
            },
            free_query=frozenset({q("limit"), q("parentId"), q("startIndex")}),
        ),
        RequestRule(
            "item",
            "GET",
            d.path("/Items"),
            fixed_query={**slim, q("recursive"): "true", q("fields"): d.item_fields},
            free_query=frozenset({q("ids")}),
        ),
        RequestRule(
            "library_page",
            "GET",
            d.path("/Items"),
            fixed_query={**slim, q("recursive"): "true", q("fields"): d.item_fields},
            free_query=library_query,
        ),
        RequestRule(
            "library_ids",
            "GET",
            d.path("/Items"),
            fixed_query={
                **slim,
                q("recursive"): "true",
                **named("DateCreated", "ProviderIds"),
            },
            free_query=library_query,
        ),
        RequestRule(
            "by_ids",
            "GET",
            d.path("/Items"),
            fixed_query={**slim, q("recursive"): "true", **named("DateCreated")},
            free_query=frozenset({q("ids")}),
        ),
        RequestRule(
            "collections",
            "GET",
            d.path("/Items"),
            fixed_query={
                **slim,
                q("recursive"): "true",
                q("includeItemTypes"): "BoxSet",
                q("sortBy"): "SortName",
                q("fields"): "ChildCount,DateCreated",
            },
            free_query=frozenset({q("limit"), q("startIndex")}),
        ),
        RequestRule(
            "collection",
            "GET",
            d.path("/Items"),
            fixed_query={**slim, q("recursive"): "true", q("fields"): "ChildCount"},
            free_query=frozenset({q("ids")}),
        ),
        RequestRule(
            "collection_items",
            "GET",
            d.path("/Items"),
            fixed_query={**slim, q("recursive"): "true", **named("DateCreated")},
            free_query=frozenset({q("parentId"), q("limit"), q("startIndex")}),
        ),
        RequestRule(
            "titles",
            "GET",
            d.path("/Items"),
            fixed_query={
                **slim,
                q("recursive"): "true",
                q("includeItemTypes"): ",".join(FIND_TYPES),
                **named("ProviderIds"),
            },
            free_query=frozenset({q("searchTerm"), q("limit")}),
        ),
        RequestRule("sessions", "GET", d.path("/Sessions")),
        RequestRule(
            "activity",
            "GET",
            d.path("/System/ActivityLog/Entries"),
            fixed_query=dict(d.activity_fixed),
            free_query=frozenset({q("startIndex"), q("limit")}),
        ),
        RequestRule(
            "tasks",
            "GET",
            d.path("/ScheduledTasks"),
            fixed_query={q("isHidden"): "false"},
        ),
        *(
            [
                RequestRule("players", "GET", d.path(d.players_path)),
                RequestRule(
                    "played",
                    "GET",
                    d.path(d.played_path),
                    fixed_query={**slim, q("enableUserData"): "true", q("recursive"): "true"},
                    free_query=frozenset(
                        {q("ids")} if d.played_in_path else {q("ids"), q("userId")}
                    ),
                ),
                RequestRule(
                    "played_list",
                    "GET",
                    d.path(d.played_path),
                    fixed_query={**slim, q("recursive"): "true", q("isPlayed"): "true"},
                    free_query=frozenset(
                        {q("includeItemTypes"), q("parentId"), q("startIndex"), q("limit")}
                        | (frozenset() if d.played_in_path else {q("userId")})
                    ),
                ),
            ]
            if d.players_path is not None
            else []
        ),
        *([RequestRule("users", "GET", d.path(d.users_path))] if d.users_path is not None else []),
        *([RequestRule("user", "GET", d.path(d.user_path))] if d.user_path is not None else []),
    )


# --- reading answers -----------------------------------------------------------------------------


_ROW_KEYS: Final = ("Id", "Name", "ItemId", "Type", "Date", "UserName", "Client")
"""Keys of which every row the app lists has at least one: an item, session, user or task has
``Id`` and ``Name``, a library (virtual folder) ``Name`` and ``ItemId``, an activity entry ``Id``,
``Name``, ``Type`` and ``Date``, a session also ``UserName`` and ``Client``."""


def _rows(value: object, kind: str, instance: str) -> list[dict[str, Any]]:
    """The objects of a list the app answers as a bare array (Jellyfin's libraries, users and
    sessions) or as ``{"Items": [...]}`` (Emby's, and every ``/Items`` answer)."""
    found = value.get("Items") if isinstance(value, dict) else value
    return read_rows(found, kind, instance, *_ROW_KEYS)


def _total(value: object, shown: int) -> int:
    """The total an answer reports, never fewer than it sent."""
    reported = whole(value.get("TotalRecordCount")) if isinstance(value, dict) else None
    return max(reported if reported is not None and reported >= 0 else 0, shown)


def _window(
    d: Dialect, answer: object, instance: str, start: int, rows: int, limit: int
) -> tuple[int, bool]:
    """The total of a list that reads on, and whether rows follow the page: ``rows`` rows read from
    ``start``. An answer that says where it starts (``StartIndex``) at another place than the one
    asked for is refused, and so is a page that reaches past the server's own total: a server that
    ignored the start would send the first page again. The total is the server's own, and with none
    a full page may be followed by more."""
    said = whole(answer.get("StartIndex")) if isinstance(answer, dict) else None
    if said is not None and said != start:
        raise UnexpectedAnswer(
            f"{d.kind} instance {instance!r}: the answer starts at another place than the one "
            "asked for, so the server did not apply the start"
        )
    reported = whole(answer.get("TotalRecordCount")) if isinstance(answer, dict) else None
    reached = start + rows if rows else 0
    if reported is not None and reported >= 0:
        if reached > reported:
            raise UnexpectedAnswer(
                f"{d.kind} instance {instance!r}: the page reaches item {reached}, past the "
                f"server's own total of {reported}, so the start was not applied"
            )
        return reported, rows > 0 and reached < reported
    return reached, rows >= limit


async def _page(
    d: Dialect,
    client: ServiceClient,
    rule: str,
    query: Mapping[str, str | int],
) -> object:
    """One page of a list that reads on. A page past the end of the list has no rows, and Emby
    then counts 0 for the whole list, not the list's own count: the count is read from the first
    row of the list, so that no empty page claims a list of none."""
    answer = await get_json(client, rule, query=query)
    start = query.get(d.param("startIndex"), 0)
    if (
        isinstance(answer, dict)
        and isinstance(start, int)
        and start > 0
        and not answer.get("Items")
        and whole(answer.get("TotalRecordCount")) in (None, 0)
    ):
        first = await get_json(
            client, rule, query={**query, d.param("startIndex"): 0, d.param("limit"): 1}
        )
        counted = whole(first.get("TotalRecordCount")) if isinstance(first, dict) else None
        if counted is not None:
            return {**answer, "TotalRecordCount": counted}
    return answer


def _id(d: Dialect, value: object) -> str | None:
    """An item's id as the app writes it, in the form the dialect's pattern allows; else None."""
    if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
        value = str(value)
    if not isinstance(value, str):
        return None
    found = value.replace("-", "").lower() if d.guid_ids else value
    return found if d.item_id.fullmatch(found) else None


def _identifier(d: Dialect, value: object) -> str | None:
    found = _id(d, value)
    return None if found is None else word(found, max_length=40, identifier=True)


def _seconds(ticks: object) -> float | None:
    count = whole(ticks)
    return round(count / TICKS_PER_SECOND, 2) if count is not None and count > 0 else None


def _positive(value: object) -> int | None:
    found = whole(value)
    return found if found is not None and found > 0 else None


def _year(value: object) -> int | None:
    found = whole(value)
    return found if found is not None and 1 <= found <= 9999 else None


# The server's type names, in the words ``plex_*`` tools use for the same things.
_TYPES: Final = {
    "movie": "movie",
    "series": "show",
    "season": "season",
    "episode": "episode",
    "musicartist": "artist",
    "musicalbum": "album",
    "audio": "track",
    "boxset": "collection",
    "video": "video",
    "tvchannel": "channel",
    "livetvchannel": "channel",
    "program": "program",
    "livetvprogram": "program",
    "tvprogram": "program",
}
_LIVE: Final = frozenset({"tvchannel", "livetvchannel", "program", "livetvprogram", "tvprogram"})
_NOT_LIVE: Final = frozenset(
    {"movie", "episode", "audio", "audiobook", "video", "musicvideo", "trailer", "recording"}
)


def _kind_of(value: object) -> str | None:
    plain = plain_word(value, max_length=30)
    return None if plain is None else plain.lower().replace(" ", "")


class Item(ToolItem):
    item_id: str | None = Field(description="The server's id for the item: the item tool takes it")
    type: str | None = Field(description="movie, show, season, episode, artist, album, track...")
    title: str | None
    show: str | None = Field(description="The show or artist, for an episode, season or track")
    season: int | None
    episode: int | None
    year: int | None
    added: str | None = Field(description="When the server added it (UTC)")


def _item(d: Dialect, meta: Mapping[str, Any]) -> Item:
    kind = _kind_of(meta.get("Type"))
    numbered = kind in ("episode", "audio")
    artist = meta.get("AlbumArtist")
    if not isinstance(artist, str) or not artist:
        artists = meta.get("Artists")
        artist = artists[0] if isinstance(artists, list) and artists else None
    show = meta.get("SeriesName") if kind in ("episode", "season") else None
    if kind in ("audio", "musicalbum"):
        show = artist
    return Item(
        item_id=_identifier(d, meta.get("Id")),
        type=word(None if kind is None else _TYPES.get(kind, kind), max_length=30),
        title=text(d.kind, "item.title", meta.get("Name")),
        show=text(d.kind, "item.show", show),
        season=_positive_or_zero(meta.get("ParentIndexNumber"))
        if numbered
        else _season(kind, meta),
        episode=_positive_or_zero(meta.get("IndexNumber")) if numbered else None,
        year=_year(meta.get("ProductionYear")),
        added=when(meta.get("DateCreated")),
    )


def _positive_or_zero(value: object) -> int | None:
    found = whole(value)
    return found if found is not None and found >= 0 else None


def _season(kind: str | None, meta: Mapping[str, Any]) -> int | None:
    return _positive_or_zero(meta.get("IndexNumber")) if kind == "season" else None


def _item_text(item: Item) -> str:
    number_ = ""
    if item.type == "episode" and item.season is not None and item.episode is not None:
        number_ = f" S{item.season:02d}E{item.episode:02d}"
    title = item.title or "(unknown)"
    return f"{item.show} -{number_} {title}" if item.show else title


class MediaOutput(ToolOutput):
    """A result that knows which of the two kinds made it, for its text."""

    _service: str = PrivateAttr(default="")

    def made_by(self, d: Dialect) -> Self:
        self._service = d.kind
        return self


class MediaPage(Paged):
    _service: str = PrivateAttr(default="")

    def made_by(self, d: Dialect) -> Self:
        self._service = d.kind
        return self


# --- the probe -----------------------------------------------------------------------------------


def probe_for(d: Dialect) -> ProbeFunction:
    async def probe(client: ServiceClient) -> Probe:
        """The version from ``/System/Info/Public``, then ``/System/Info``, which needs the key."""
        public = as_app_dict(
            await get_json(client, "public"), d.kind, client.instance, "Version", "Id"
        )
        info = as_app_dict(await get_json(client, "info"), d.kind, client.instance, "Version", "Id")
        # Jellyfin names itself ("Jellyfin Server"); Emby's public answer has no such field, so an
        # answer with Jellyfin's name is not Emby's, and no name proves nothing (#560).
        for answer in (public, info):
            if (wrong := other_app(answer.get("ProductName"), d.kind)) is not None:
                return Probe(version=None, problem=wrong, reason=reasons.UNEXPECTED_ANSWER)
        pending = flag(info.get("HasPendingRestart"))
        return Probe(
            version=clean_version(public.get("Version")),
            note=f"{d.label} has a restart pending" if pending else None,
        )

    return probe


# --- libraries -----------------------------------------------------------------------------------


class Library(ToolItem):
    library_id: str | None = Field(description="The recent tool takes it as library_id")
    title: str | None
    type: str | None = Field(description="movies, tvshows, music, boxsets... (null if mixed)")
    refreshing: bool | None = Field(description="True while the server is scanning it")
    refresh_percent: float | None


class Libraries(MediaOutput):
    instance: str
    libraries: list[Library]
    more_libraries: bool

    def text(self) -> str:
        lines = [f"{self._service} {self.instance}: {len(self.whole().libraries)} libraries"]
        lines.extend(
            f"{lib.library_id or '?'}: {lib.title or '?'} ({lib.type or '?'})"
            for lib in self.libraries
        )
        return "\n".join(lines)


def _library(d: Dialect, folder: Mapping[str, Any]) -> Library:
    status = folder.get("RefreshStatus")
    progress = number(folder.get("RefreshProgress"))
    return Library(
        library_id=_identifier(d, folder.get("ItemId")),
        title=text(d.kind, "library.title", folder.get("Name"), max_length=100),
        type=word(folder.get("CollectionType"), max_length=30),
        refreshing=None if not isinstance(status, str) else status == "Active",
        refresh_percent=round(progress, 1)
        if progress is not None and 0 <= progress <= 100
        else None,
    )


def _folders(d: Dialect, answer: object, instance: str) -> list[dict[str, Any]]:
    """The libraries an answer lists, without a channel library: a channel's id as a parent makes
    the server ask the channel plugin's remote server (PRD R1), so none is offered or used."""
    return [
        f
        for f in _rows(answer, d.kind, instance)
        if _kind_of(f.get("CollectionType")) != "channels"
    ]


async def libraries(d: Dialect, context: ToolContext, arguments: InstanceInput) -> Libraries:
    instance = choose_instance(context, d.kind, arguments.instance)
    client = context.client(instance)
    try:
        folders = _folders(d, await get_json(client, "libraries"), instance)
    finally:
        await client.aclose()
    return Libraries(
        instance=instance,
        libraries=[_library(d, f) for f in folders[:MAX_LIBRARIES]],
        more_libraries=len(folders) > MAX_LIBRARIES,
    ).made_by(d)


# --- the titles of recently added items, and the search for stack_find ---------------------------


def _checked_types(
    d: Dialect,
    items: Sequence[Mapping[str, Any]],
    allowed: Sequence[str],
    instance: str,
    *,
    folded: bool = False,
) -> list[Mapping[str, Any]]:
    """The items, or an error if one is of a type that was not asked for: the server then ignored
    the type filter (Jellyfin ignores a query name it does not know), and what came is not what the
    question was.

    With ``folded``, a ``BoxSet`` row that was not asked for is left out and not refused: it is the
    one thing a server that applied the filter may still put in, standing for movies of a
    collection (Jellyfin before 10.7 does not know ``collapseBoxSetItems``). Any other type still
    refuses the answer, and the caller says how many rows were left out."""
    wanted = {t.lower() for t in allowed}
    kept = []
    for meta in items:
        kind = _kind_of(meta.get("Type"))
        if kind in wanted:
            kept.append(meta)
        elif not (folded and kind == "boxset"):
            raise UnexpectedAnswer(
                f"{d.kind} instance {instance!r}: the answer holds an item of a type that was "
                "not asked for, so the server did not apply the filter"
            )
    return kept


class RecentInput(OffsetInput):
    narrows = ("library_id",)
    library_id: str | None = None


class Recent(MediaPage):
    items_field = "items"

    library_id: str | None
    items: list[Item]
    next_offset: int | None = Field(
        description="The offset that reads on from the last item shown; null on the last page"
    )
    note: str | None = Field(
        description="Set when entries were left out, as '1 entry of another kind left out': a "
        "collection the server put in place of movies it holds, which are then not listed"
    )
    places: list[int] = Field(
        default_factory=list,
        description="Internal, and never in an answer: the place in the server's list of each "
        "item shown, so that a cut leads on from the right one",
    )
    hidden_fields = ("places",)
    empty_page_is_the_end = True

    def past_end_note(self, arguments: ToolInput) -> str | None:
        # A last page of entries that were all left out isn't past the end: the note says it.
        return None if self.note else super().past_end_note(arguments)

    def first(self, count: int) -> Self:
        """Cut to ``count`` items: the list is read on from the first one left out, whatever
        rows the server sent that this tool does not list lie between."""
        left = self.places[count:]
        shorter = super().first(count)
        if not left:
            return shorter
        return shorter.model_copy(update={"next_offset": left[0], "places": self.places[:count]})

    def text(self) -> str:
        lines = [f"{self._service} {self.instance}: {self.returned} of {self.total} recently added"]
        lines.extend(f"{i.added or '?'}: {_item_text(i)} ({i.type or '?'})" for i in self.items)
        if self.note:
            lines.append(self.note)
        return "\n".join(lines)


async def recent(d: Dialect, context: ToolContext, arguments: RecentInput) -> Recent:
    instance = choose_instance(context, d.kind, arguments.instance)
    query: dict[str, str | int] = {
        d.param("limit"): arguments.limit,
        d.param("startIndex"): arguments.offset,
    }
    wanted = None if arguments.library_id is None else _scoped(d, arguments.library_id)
    client = context.client(instance)
    try:
        if wanted is not None:
            # Only an id the server's own list of libraries names is sent as a parent.
            named = _folders(d, await get_json(client, "libraries"), instance)
            if wanted not in {_id(d, f.get("ItemId")) for f in named}:
                raise NotFound(
                    f"{d.kind} instance {instance!r}: no library with that id; "
                    f"{d.kind}_libraries lists them"
                )
            query[d.param("parentId")] = wanted
        answer = await _page(d, client, "recent", query)
    finally:
        await client.aclose()
    rows = _rows(answer, d.kind, instance)
    rows = rows[: arguments.limit]
    kept = _checked_types(d, rows, RECENT_TYPES, instance, folded=True)
    left_out = len(rows) - len(kept)
    items = [_item(d, m) for m in kept]
    places = [
        arguments.offset + position
        for position, m in enumerate(rows)
        if _kind_of(m.get("Type")) != "boxset"
    ]
    # The server's total counts the rows left out; of those past this page it says nothing, so
    # with more pages the total is an upper bound and the note says so.
    server_total, more = _window(d, answer, instance, arguments.offset, len(rows), arguments.limit)
    total = max(server_total - left_out, arguments.offset + len(items) if items else 0)
    truncated = more
    note = None
    if left_out:
        note = f"{left_out} {'entry' if left_out == 1 else 'entries'} of another kind left out"
        if truncated:
            note += "; the total may still count more of them past this page"
    return Recent(
        instance=instance,
        library_id=arguments.library_id,
        total=total,
        returned=len(items),
        truncated=truncated,
        items=items,
        next_offset=arguments.offset + len(rows) if more and rows else None,
        note=note,
        places=places,
    ).made_by(d)


def _scoped(d: Dialect, value: str) -> str:
    """An id from a tool's argument, in the form the dialect writes ids in, or an error."""
    found = _id(d, value)
    if found is None:
        raise BadArguments(f"an id is {d.item_id_text}")
    return found


def _holds(meta: Mapping[str, Any], wanted: str) -> bool:
    name = meta.get("Name")
    return isinstance(name, str) and wanted in fold(name)


class FoundItem(Item, TitleIds):
    """An item ``stack_find`` found, with the ids in its ``ProviderIds``."""


async def find_titles(
    d: Dialect, context: ToolContext, instance: str, wanted: str, limit: int
) -> tuple[list[FoundItem], bool]:
    """Movies, shows and albums whose title holds ``wanted``, and whether there were more.

    The server searches (from Jellyfin 12 through any search plugin the operator installed, and
    otherwise its own database); every item is checked again here for its type and its title.
    """
    folded = fold(wanted)
    client = context.client(instance)
    try:
        answer = await get_json(
            client, "titles", query={d.param("searchTerm"): wanted, d.param("limit"): limit}
        )
    finally:
        with anyio.move_on_after(CLOSE_SECONDS, shield=True):
            await client.aclose()
    rows = _rows(answer, d.kind, instance)
    _checked_types(d, rows, FIND_TYPES, instance)
    found = [
        FoundItem(
            **_item(d, m).model_dump(), **ids_from_provider(m.get("ProviderIds")).model_dump()
        )
        for m in rows[:limit]
        if _holds(m, folded)
    ]
    # Titles dropped by the second check are not "more": the server sent them.
    return found, _total(answer, len(rows)) > min(len(rows), limit)


# --- one item ------------------------------------------------------------------------------------


class ItemInput(InstanceInput):
    item_id: str


class MediaVersion(ToolItem):
    """One version of an item's media, as the server's database has it; never its file's path."""

    duration_seconds: float | None = Field(description="Its running time")
    size_bytes: int | None
    container: str | None
    bitrate: int | None = Field(description="Its overall bitrate, in kbit/s")
    video_codec: str | None
    width: int | None
    height: int | None
    video_bitrate: int | None = Field(description="The video stream's bitrate, in kbit/s")
    video_frame_rate: float | None = Field(description="The video stream's frames per second")


def _kbps(value: object) -> int | None:
    found = _positive(value)
    return None if found is None else max(1, found // 1000)


def _video_stream(source: Mapping[str, Any]) -> Mapping[str, Any]:
    streams = source.get("MediaStreams")
    if isinstance(streams, list):
        for stream in streams:
            if isinstance(stream, dict) and plain_word(stream.get("Type")) == "Video":
                return stream
    return {}


def _media(source: Mapping[str, Any]) -> MediaVersion:
    stream = _video_stream(source)
    rate = number(stream.get("RealFrameRate", stream.get("AverageFrameRate")))
    return MediaVersion(
        duration_seconds=_seconds(source.get("RunTimeTicks")),
        size_bytes=_positive(source.get("Size")),
        container=word(source.get("Container"), max_length=30),
        bitrate=_kbps(source.get("Bitrate")),
        video_codec=word(stream.get("Codec"), max_length=20),
        width=_positive(stream.get("Width")),
        height=_positive(stream.get("Height")),
        video_bitrate=_kbps(stream.get("BitRate")),
        video_frame_rate=round(rate, 3) if rate is not None and 0 < rate < 1000 else None,
    )


_EXTERNAL: Final = (("Imdb", "imdb"), ("Tmdb", "tmdb"), ("Tvdb", "tvdb"))
_EXTERNAL_VALUE: Final = re.compile(r"[A-Za-z0-9._-]{1,40}")


def _external_ids(meta: Mapping[str, Any]) -> list[str]:
    """imdb://, tmdb:// and tvdb:// ids, in the form ``plex_item`` gives them."""
    provided = meta.get("ProviderIds")
    if not isinstance(provided, dict):
        return []
    lowered = {k.lower(): v for k, v in provided.items() if isinstance(k, str)}
    found = []
    for key, scheme in _EXTERNAL:
        value = lowered.get(key.lower())
        if isinstance(value, str) and _EXTERNAL_VALUE.fullmatch(value):
            found.append(f"{scheme}://{value}")
    return found


# What may carry a play mark of its own: a series, a season, a collection or an album does not
# (the server works its mark out from the parts), so a part of one of those is asked about instead.
_PLAYABLE: Final = frozenset({"movie", "episode", "video", "track", "musicvideo", "trailer"})
MAX_PLAYERS: Final = 25
PLAYER_READS_AT_ONCE: Final = 4
_USER_ID: Final = re.compile(r"[0-9a-f]{32}")
_SKIPPED_USER: Final = frozenset({401, 403, 404})


@dataclass(frozen=True)
class _Mark:
    """Whether anybody has played an item, over the users the server lists."""

    anyone: bool | None
    played: int | None
    read: int
    total: int | None
    note: str


def _user_id(value: object) -> str | None:
    found = value.replace("-", "").lower() if isinstance(value, str) else None
    return found if found is not None and _USER_ID.fullmatch(found) else None


def _marked(d: Dialect, answer: object, instance: str, wanted: str) -> bool | None:
    """The play mark one user has on the item, from that user's read of it. None where the answer
    does not hold the item (the user may not see it) or holds no mark: that is not "not played"."""
    for meta in _rows(answer, d.kind, instance):
        if _id(d, meta.get("Id")) == wanted:
            data = meta.get("UserData")
            played = data.get("Played") if isinstance(data, dict) else None
            return played if isinstance(played, bool) else None
    return None


async def _marks(d: Dialect, client: ServiceClient, instance: str, wanted: str) -> _Mark:
    """Read the item once for each user (at most :data:`MAX_PLAYERS`), with the API key: the mark
    belongs to a user, and the server's play count does not stand for it (Emby has ``Played`` true
    with a count of 0). Only the mark is read. A user whose read is refused or does not hold the
    item, or any read after a failure, counts as not read; unread is never "not played"."""
    try:
        listed = await get_json(client, "players")
        rows = _rows(listed, d.kind, instance)
    except (ServiceError, UnexpectedAnswer):
        return _Mark(
            None, None, 0, None, "The list of users could not be read, so no one's mark was."
        )
    users = list(dict.fromkeys(u for u in (_user_id(r.get("Id")) for r in rows) if u))
    total = max(len(users), _total(listed, len(rows)))
    results: dict[int, bool] = {}
    stopped = False
    limiter = anyio.CapacityLimiter(PLAYER_READS_AT_ONCE)

    async def read(position: int, user: str) -> None:
        nonlocal stopped
        async with limiter:
            if stopped:
                return
            try:
                answer = await get_json(
                    client,
                    "played",
                    path={"user": user} if d.played_in_path else None,
                    query={
                        d.param("ids"): wanted,
                        **({} if d.played_in_path else {d.param("userId"): user}),
                    },
                )
                mark = _marked(d, answer, instance, wanted)
            except ServiceError as error:
                # A refusal or a missing user is that user's; any other failure ends the reads.
                stopped = stopped or error.status not in _SKIPPED_USER
                return
            except UnexpectedAnswer:
                return
            if mark is not None:
                results[position] = mark

    async with anyio.create_task_group() as group:
        for position, user in enumerate(users[:MAX_PLAYERS]):
            group.start_soon(read, position, user)
    marks = list(results.values())
    played = sum(marks)
    unread = total - len(marks)
    if played:
        anyone: bool | None = True
    elif marks and not unread:
        anyone = False
    else:
        anyone = None
    if total == 0:
        note = "The server lists no users, so there is no mark to read."
    elif not unread:
        note = (
            f"Read for all {total} users. Another copy of the film in another folder is another "
            "item with its own mark."
            if not played
            else f"Read for all {total} users."
        )
    else:
        note = (
            f"Read for {len(marks)} of {total} users; the other {unread} were not read (more than "
            f"{MAX_PLAYERS} users, a refused read, or an item they cannot see). "
            + (
                "At least that many have played it."
                if played
                else "No mark found among those read does not mean it was not played."
            )
        )
    return _Mark(anyone, played if marks else None, len(marks), total, note)


class ItemDetail(MediaOutput):
    instance: str
    item: Item
    played_by_anyone: bool | None = Field(
        description="True if at least one user has the item marked as played on the server; "
        "false only if every user the server lists was read and none has the mark on this item "
        "(a short or unfinished play leaves none, and another copy of the film in another folder "
        "has its own mark: false says nothing of it); null if that could not "
        "be read for every user (see played_note) or the item is a show, season, collection or "
        "album, whose parts carry the mark. A mark set by hand counts, and so does a play of a "
        "few seconds that the activity log keeps no more. Never read null as not played"
    )
    users_played: int | None = Field(
        description="How many of the users read have it marked as played (at least that many "
        "when users_read is less than users_total); no names"
    )
    users_read: int = Field(description="Users whose mark was read")
    users_total: int | None = Field(description="Users the server lists")
    played_note: str = Field(description="What was read, or why it was not")
    external_ids: list[str] = Field(description="imdb://, tmdb:// and tvdb:// ids")
    media: list[MediaVersion] = Field(
        description="Each version of its media (an episode or film may have several): running "
        "time, size, codec, size in pixels and bitrates"
    )

    def text(self) -> str:
        return (
            f"{self._service} {self.instance}: {_item_text(self.item)} ({self.item.type or '?'}): "
            f"{', '.join(self.external_ids) or 'no external ids'}. "
            f"{_played_text(self)}"
        )


def _played_text(detail: ItemDetail) -> str:
    if detail.played_by_anyone is None:
        said = "Whether anyone has played it is not known."
    elif detail.played_by_anyone:
        said = f"Marked as played by {detail.users_played} user(s)."
    else:
        said = "No user has the mark on this item (a short or unfinished play leaves none)."
    return f"{said} {detail.played_note}"


async def item(d: Dialect, context: ToolContext, arguments: ItemInput) -> ItemDetail:
    instance = choose_instance(context, d.kind, arguments.instance)
    wanted = _scoped(d, arguments.item_id)
    client = context.client(instance)
    try:
        answer = await get_json(client, "item", query={d.param("ids"): wanted})
        found = [m for m in _rows(answer, d.kind, instance) if _id(d, m.get("Id")) == wanted]
        if not found:
            raise NotFound(f"{d.kind} instance {instance!r}: no item with that id")
        meta = found[0]
        shown = _item(d, meta)
        if d.players_path is None:
            mark = _Mark(None, None, 0, None, "This server's users are not read.")
        elif shown.type in _PLAYABLE:
            mark = await _marks(d, client, instance, wanted)
        else:
            mark = _Mark(
                None,
                None,
                0,
                None,
                "Only a film, episode, video or track has a mark of its own: ask about its parts.",
            )
    finally:
        await client.aclose()
    sources = meta.get("MediaSources")
    versions = [s for s in sources if isinstance(s, dict)] if isinstance(sources, list) else []
    return ItemDetail(
        instance=instance,
        item=shown,
        external_ids=_external_ids(meta),
        media=[_media(s) for s in versions[:MAX_MEDIA]],
        played_by_anyone=mark.anyone,
        users_played=mark.played,
        users_read=mark.read,
        users_total=mark.total,
        played_note=mark.note,
    ).made_by(d)


# --- the whole library as a list, with the played mark (#536) ------------------------------------

# What ``type`` names, as the server's own type names it.
LIBRARY_TYPES: Final = {
    "movie": "Movie",
    "series": "Series",
    "episode": "Episode",
    "album": "MusicAlbum",
    "video": "Video",
}
# Of these, the ones that carry a play mark of their own: a series or an album has none, the server
# works its mark out from the parts.
_MARKED_TYPES: Final = frozenset({"movie", "episode", "video"})
SCAN_PAGE: Final = 1000
MAX_SCAN: Final = 50_000
MAX_PLAYED_PAGES: Final = 50
MAX_LIBRARY_PAGE: Final = 100
_SORTS: Final = {
    "added": ("DateCreated,SortName", "Descending"),
    "title": ("SortName", "Ascending"),
}
_ISO: Final = r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2}(\.\d{1,6})?)?)?(Z|[+-]\d{2}:\d{2})?$"


class LibraryInput(InstanceInput):
    pages_by = "offset"
    narrows = ("library_id", "type", "added_since", "added_before", "played")

    limit: int = Field(default=50, ge=1, le=MAX_LIBRARY_PAGE, description="Most items (1 to 100)")
    offset: int = Field(
        default=0,
        ge=0,
        le=MAX_OFFSET,
        description="Items to skip in the filtered, sorted list: the next_offset of an earlier "
        "answer reads on",
    )
    type: Literal["movie", "series", "episode", "album", "video"] = Field(
        default="movie",
        description="What to list: movie (the default), series, episode, album or video",
    )
    library_id: str | None = None
    added_since: str | None = Field(
        default=None,
        max_length=40,
        pattern=_ISO,
        description="Only items added to the server at or after this ISO 8601 date (UTC when it "
        "has no zone), such as 2026-12-01",
    )
    added_before: str | None = Field(
        default=None,
        max_length=40,
        pattern=_ISO,
        description="Only items added to the server before this ISO 8601 date",
    )
    sort: Literal["added", "title"] = Field(
        default="added", description="added (newest first, the default) or title (A to Z)"
    )
    played: Literal["show", "nobody", "somebody"] | None = Field(
        default=None,
        description="Whether users have played each item, read for every user the server lists "
        "(at most 25): show adds the mark to each item; nobody lists only items no user has "
        "marked as played; somebody only those at least one has. Only for movie, episode and "
        "video, and it takes more requests than a plain list",
    )

    @field_validator("added_since", "added_before")
    @classmethod
    def _iso(cls, value: str | None) -> str | None:
        if value is None:
            return None
        normal = when(value)
        if normal is None:
            raise ValueError("give an ISO 8601 date or time, such as 2026-12-01")
        return normal


class LibraryItem(Item):
    size_bytes: int | None = Field(description="The size of its files together, all versions")
    height: int | None = Field(description="The height in pixels of its tallest video: 2160 is 4K")
    versions: int = Field(description="How many versions (files) of it the server has")
    external_ids: list[str] = Field(description="imdb://, tmdb:// and tvdb:// ids")
    played_by_anyone: bool | None = Field(
        description="Whether any user has the item MARKED as played on the server: true if one "
        "has; false only if every user the server lists was read and none has it marked, which "
        "is not the same as nobody having watched it (a play part way through, a short play and "
        "a play on a device that did not report leave no mark); null if not asked for (`played` "
        "unset) or not known for every user. Never read null as not played. It is about this item "
        "only: another copy of the same title is another item with its own mark"
    )
    users_played: int | None = Field(
        description="How many of the users read have it marked as played, no names"
    )
    users_part_way: int | None = Field(
        description="How many of the users read are part way through it (a position saved, no "
        "mark): somebody who started it, so it is not an item nobody watched"
    )
    users_read: int | None = Field(description="Users whose mark of this item was read")
    other_copies: int | None = Field(
        description="How many other items of this type, anywhere on the server, share an "
        "external id with it (another copy of the same title); null where not looked for (set "
        "only with `played` nobody or somebody), not known (the server was too large to read to "
        "the end) or not knowable (the item has no external id)"
    )
    other_copy_played: bool | None = Field(
        description="True if a user has marked another copy as played (only with nobody or "
        "somebody); null otherwise, which does not mean that no copy was played"
    )


class LibraryList(MediaOutput):
    items_field = "items"

    instance: str
    type: str
    library_id: str | None
    played: str | None = Field(description="The `played` filter asked for, if any")
    total: int = Field(
        description="How many items match the filter, as far as it is known (see total_bound)"
    )
    exact_total: bool = Field(
        description="True when total counts the items that match, to the end of the library"
    )
    total_bound: Literal["at_most", "at_least", "not_known"] | None = Field(
        description="Which way an inexact total is off. at_most: the real number is no larger "
        "(`nobody`: items no user read has in a played list, before the shown ones are checked "
        "one by one); at_least: no smaller (a date filter on a library too large to read to the "
        "end); not_known: it may be larger or smaller (`somebody`, which misses what a user "
        "cannot see or was not read for, and counts what the check then drops). Null if exact"
    )
    offset: int = Field(default=0, exclude_if=lambda value: value == 0)
    returned: int
    truncated: bool
    next_offset: int | None = Field(
        description="The offset that reads on from the last item shown; null on the last page"
    )
    users_total: int | None = Field(description="Users the server lists, when `played` was asked")
    users_read: int | None = Field(
        description="The fewest users whose mark was read for any item shown; with no item shown, "
        "the users whose played items were read to the end"
    )
    list_seconds_ago: int | None = Field(
        description="How old the list of items is, in seconds, where MCParr kept it from an "
        "earlier call (for a minute): an item added since is not in it. Marks are always read now"
    )
    left_out_unread: int | None = Field(
        description="`nobody` and `somebody`: items of the page left out because the mark of "
        "not every user could be read for them, so they cannot be said to be played by nobody "
        "(or by somebody); counted here"
    )
    left_out_part_way: int | None = Field(
        description="`nobody`: items of the page left out because a user is part way through "
        "them, which are not items nobody watched"
    )
    scanned: int | None = Field(
        description="Items of the library read to answer the filter (in pages of 1,000, at most "
        "50,000); null where the server filtered and paged itself"
    )
    items: list[LibraryItem]
    note: str | None = Field(description="What was left out or could not be read, in words")
    places: list[int] = Field(
        default_factory=list,
        description="Internal, and never in an answer: the place in the filtered list of each "
        "item shown, so that a cut leads on from the right one",
    )
    hidden_fields = ("places",)
    empty_page_is_the_end = True

    def past_end_note(self, arguments: ToolInput) -> str | None:
        # Not where the list has items at this place: the check of each user's mark, or an entry
        # that couldn't be read, emptied the page, and what was left out is said instead.
        if self.note or self.offset < (self.total or 0):
            return None
        return super().past_end_note(arguments)

    def first(self, count: int) -> Self:
        """Cut to ``count`` items: reading on starts right after the last one kept."""
        shorter = super().first(count)
        if count <= 0 or not self.items or len(self.places) != len(self.items):
            return shorter
        # Items the check left out of the page lie between the ones kept: read on from the place
        # of the last one kept, not from a count of them.
        return shorter.model_copy(
            update={"next_offset": self.places[count - 1] + 1, "places": self.places[:count]}
        )

    def read_on_unsure(self) -> bool:
        # A page of `nobody` or `somebody` is the page of the filtered list less the items the
        # check then left out, so it may be empty while the list goes on.
        return self.next_offset is not None and self.played in ("nobody", "somebody")

    def unsure_words(self) -> str:
        return "a page may hold no item that fits while the list goes on"

    def text(self) -> str:
        said = {
            "at_most": " at most",
            "at_least": " at least",
            "not_known": " an unknown number, about",
        }.get(self.total_bound or "", "")
        lines = [
            f"{self._service} {self.instance}: {self.returned} of{said} {self.total} "
            f"{self.type} items" + (f" (from {self.offset + 1})" if self.returned else "")
        ]
        for i in self.items:
            size = f"{i.size_bytes / 1024**3:.1f} GiB" if i.size_bytes else "size ?"
            high = f"{i.height}p" if i.height else "?p"
            mark = ""
            if i.played_by_anyone is True:
                mark = f", marked played by {i.users_played}"
            elif i.played_by_anyone is False:
                mark = ", marked played by nobody"
            elif i.users_read is not None:
                mark = ", marked played: not known"
            if i.users_part_way:
                mark += f", {i.users_part_way} part way through"
            if self.played in ("nobody", "somebody"):
                if i.other_copies is None:
                    mark += ", other copies not known"
                elif i.other_copies:
                    mark += f", {i.other_copies} other copies"
            lines.append(
                f"{i.item_id or '?'}: {_item_text(i)} ({i.year or '?'}), {high}, {size}, "
                f"added {(i.added or '?')[:10]}{mark}"
            )
        lines.extend(self.own_notes())
        return "\n".join(lines)

    def own_notes(self) -> list[str]:
        said: list[str] = []
        if self.users_total is not None:
            if not self.users_total:
                said.append("The list of users could not be read, so no mark was.")
            elif self.items and all(i.users_read == self.users_total for i in self.items):
                said.append(
                    f"For the items shown, marks were read for all {self.users_total} users. A "
                    "mark belongs to one item: another copy of a title in another folder has "
                    "its own."
                )
            elif not self.items and self.users_read != self.users_total:
                # Why the page is empty is said below, by the count of what was left out: a page
                # past the end, or a filter nothing fits, is empty for another reason.
                said.append(f"Marks were read for {self.users_read} of {self.users_total} users.")
            elif any(i.users_read != self.users_total for i in self.items):
                said.append(
                    "For some items the marks of not every user could be read (`users_read` is "
                    f"below {self.users_total}): such an item says `played_by_anyone` null, "
                    "which is not played. A user counts as unread for an item the server sends "
                    "no mark or no saved position for, or that the user may not see."
                )
        if self.left_out_unread:
            who = "nobody" if self.played == "nobody" else "somebody"
            said.append(
                f"{counted(self.left_out_unread, 'item')} left out, since not every user's mark "
                f"could be read there: that is not enough to say played by {who}."
            )
        if self.played == "nobody":
            said.append(
                "This is not the number of films that can be deleted: it counts items no user "
                "read has MARKED as played. A film somebody is part way through is left out"
                f"{'' if self.left_out_part_way is None else f' ({self.left_out_part_way} here)'}"
                ", but a play that left no mark (a few seconds, a device that did not report), "
                "a user not read, and a film watched somewhere else are not seen."
            )
        if self.played in ("nobody", "somebody") and any(
            i.other_copies is None for i in self.items
        ):
            said.append(
                "Whether another copy of a title exists is not known for the items marked "
                "`other_copies` null: they have no external id to match a copy by, or the "
                "server was not read to its end."
            )
        if self.played == "nobody" and self.items:
            said.append(
                "A copy of a title in another folder is another item: if somebody is part way "
                "through a copy, it is not seen here."
            )
        if self.list_seconds_ago:
            said.append(
                f"The list of items was read {self.list_seconds_ago} seconds ago and is kept "
                "for a minute: an item added since is not in it. The marks were read now."
            )
        if self.total_bound == "at_most":
            said.append(
                "The total is at most this: it is the library less each read user's own list of "
                "played items, before the shown items are checked one by one."
            )
        elif self.total_bound == "at_least":
            said.append("The total is at least this: the library was read only in part.")
        elif self.total_bound == "not_known":
            said.append(
                "The total is not known: each user's own list of played items leaves out what "
                "the user cannot see, and a user not read is missing."
            )
        if self.note:
            said.append(self.note)
        return said


def _library_page(d: Dialect, answer: object, instance: str, kind: str) -> list[Mapping[str, Any]]:
    return _checked_types(d, _rows(answer, d.kind, instance), (kind,), instance)


@dataclass(frozen=True)
class _Users:
    ids: list[str]
    total: int
    listed: bool


async def _users(d: Dialect, client: ServiceClient, instance: str) -> _Users:
    """The users the server lists: their ids (at most :data:`MAX_PLAYERS` are read) and how many
    there are. ``listed`` is False where the list could not be read."""
    try:
        listed = await get_json(client, "players")
        rows = _rows(listed, d.kind, instance)
    except (ServiceError, UnexpectedAnswer):
        return _Users([], 0, False)
    users = list(dict.fromkeys(u for u in (_user_id(r.get("Id")) for r in rows) if u))
    return _Users(users[:MAX_PLAYERS], max(len(users), _total(listed, len(rows))), True)


async def _played_ids(
    d: Dialect,
    client: ServiceClient,
    instance: str,
    users: list[str],
    query: Mapping[str, str | int],
) -> tuple[set[str], int]:
    """The ids of the items each user has marked as played (the server's own filter ``isPlayed``
    for that user), over all users, and how many users were read to the end of their list. A user
    whose read is refused or fails, or whose list is longer than the bound, is not read."""
    played: set[str] = set()
    complete = 0
    stopped = False
    limiter = _limiter(client, instance)

    async def read(user: str) -> None:
        nonlocal complete, stopped
        mine: set[str] = set()
        async with limiter:
            start = 0
            for _ in range(MAX_PLAYED_PAGES):
                if stopped:
                    return
                try:
                    answer = await get_json(
                        client,
                        "played_list",
                        path={"user": user} if d.played_in_path else None,
                        query={
                            **query,
                            d.param("startIndex"): start,
                            d.param("limit"): SCAN_PAGE,
                            **({} if d.played_in_path else {d.param("userId"): user}),
                        },
                    )
                    rows = _rows(answer, d.kind, instance)
                    _, more = _window(d, answer, instance, start, len(rows), SCAN_PAGE)
                except ServiceError as error:
                    stopped = stopped or error.status not in _SKIPPED_USER
                    return
                except UnexpectedAnswer:
                    return
                mine.update(i for i in (_id(d, r.get("Id")) for r in rows) if i is not None)
                start += len(rows)
                if not more or not rows:
                    played.update(mine)
                    complete += 1
                    return

    async with anyio.create_task_group() as group:
        for user in users:
            group.start_soon(read, user)
    return played, complete


@dataclass(frozen=True)
class _Scan:
    ids: list[str]
    keys: dict[str, tuple[str, ...]]
    read: int
    complete: bool
    at: float = 0.0


async def _scan(
    d: Dialect,
    client: ServiceClient,
    instance: str,
    kind: str,
    query: Mapping[str, str | int],
    arguments: LibraryInput,
) -> _Scan:
    """The library's ids in the order asked for, read in pages of :data:`SCAN_PAGE` (at most
    :data:`MAX_SCAN` items), with the date added and external ids of each. The date filters apply
    here; and where the list is newest first and has gone past ``added_since``, the read stops,
    since every later item is older."""
    since = datetime.fromisoformat(arguments.added_since) if arguments.added_since else None
    before = datetime.fromisoformat(arguments.added_before) if arguments.added_before else None
    newest_first = arguments.sort == "added"
    ids: list[str] = []
    keys: dict[str, tuple[str, ...]] = {}
    read = 0
    complete = False
    while read < MAX_SCAN:
        answer = await get_json(
            client,
            "library_ids",
            query={**query, d.param("startIndex"): read, d.param("limit"): SCAN_PAGE},
        )
        rows = _library_page(d, answer, instance, kind)
        _, more = _window(d, answer, instance, read, len(rows), SCAN_PAGE)
        done = not more or not rows
        for meta in rows:
            read += 1
            found = _id(d, meta.get("Id"))
            added = when(meta.get("DateCreated"))
            moment = datetime.fromisoformat(added) if added else None
            if since is not None and newest_first and moment is not None and moment < since:
                done = True
                break
            if found is None:
                continue
            if (since is not None or before is not None) and moment is None:
                continue
            if since is not None and moment is not None and moment < since:
                continue
            if before is not None and moment is not None and moment >= before:
                continue
            ids.append(found)
            keys[found] = tuple(_external_ids(meta))
        if done:
            complete = True
            break
    return _Scan(ids, keys, read, complete, _clock())


# What a read of the library's ids leaves in the process, in memory only, for a minute: ids and
# external ids, never a mark (marks are read anew for each answer, so a film watched a minute ago
# counts). A scan that was cut at its limit is not kept, so the next call may get further.
SCAN_KEEP_SECONDS: Final = 60.0
MAX_KEPT_SCANS: Final = 4
_KEPT_SCANS: dict[tuple[object, ...], _Scan] = {}
_SCAN_FLIGHTS: dict[tuple[object, ...], anyio.Event] = {}


def _clock() -> float:
    return time.monotonic()


_LIMITERS: dict[tuple[str, str], anyio.CapacityLimiter] = {}


def _limiter(client: ServiceClient, instance: str) -> anyio.CapacityLimiter:
    """One limit on the reads of users' marks for a server, across the calls that run at once:
    five calls read each user for themselves, but never more than :data:`PLAYER_READS_AT_ONCE`
    reads are on their way to one server."""
    key = (instance, client.fingerprint())
    found = _LIMITERS.get(key)
    if found is None:
        found = _LIMITERS[key] = anyio.CapacityLimiter(PLAYER_READS_AT_ONCE)
    return found


def forget_scans() -> None:
    """Drop every kept scan: the server calls it when it stops, and tests between tests."""
    _KEPT_SCANS.clear()
    _LIMITERS.clear()


def _keep_scan(key: tuple[object, ...], found: _Scan) -> None:
    now = _clock()
    for old in [
        k
        for k, v in _KEPT_SCANS.items()
        if now - v.at >= SCAN_KEEP_SECONDS or (k[0] == key[0] and k[1] != key[1])
    ]:
        del _KEPT_SCANS[old]
    if not found.complete:
        return
    while len(_KEPT_SCANS) >= MAX_KEPT_SCANS:
        del _KEPT_SCANS[min(_KEPT_SCANS, key=lambda k: _KEPT_SCANS[k].at)]
    _KEPT_SCANS[key] = found


async def _kept_scan(
    d: Dialect,
    client: ServiceClient,
    instance: str,
    kind: str,
    query: Mapping[str, str | int],
    arguments: LibraryInput,
) -> _Scan:
    """:func:`_scan`, or the one kept for a minute for the same instance (its address and
    credential as they are now), type, query and dates; or the read another call has under way."""
    key: tuple[object, ...] = (
        instance,
        client.fingerprint(),
        d.kind,
        kind,
        tuple(sorted(query.items())),
        arguments.added_since,
        arguments.added_before,
        arguments.sort,
    )
    while True:
        kept = _KEPT_SCANS.get(key)
        if kept is not None and _clock() - kept.at < SCAN_KEEP_SECONDS:
            return kept
        flight = _SCAN_FLIGHTS.get(key)
        if flight is None:
            break
        await flight.wait()  # another call reads it: take what it kept, or read it here
    flight = _SCAN_FLIGHTS[key] = anyio.Event()
    try:
        found = await _scan(d, client, instance, kind, query, arguments)
        _keep_scan(key, found)
        return found
    finally:
        del _SCAN_FLIGHTS[key]
        flight.set()


async def _marks_of(
    d: Dialect, client: ServiceClient, instance: str, users: _Users, ids: list[str]
) -> dict[str, tuple[int, int, int]]:
    """For each id, how many users have it marked as played, how many users' marks of it were
    read, and how many are part way through it (a saved position and no mark), with one read of
    the ids (at most :data:`IDS_PER_READ` at a time) for each user. A user whose read is refused,
    whose answer leaves the item out (an item the user may not see) or holds no mark or position
    for it, is not counted as having read it."""
    seen: dict[str, list[tuple[bool, bool]]] = {i: [] for i in ids}
    stopped = False
    limiter = _limiter(client, instance)

    async def read(user: str, chunk: list[str]) -> None:
        nonlocal stopped
        async with limiter:
            if stopped:
                return
            try:
                answer = await get_json(
                    client,
                    "played",
                    path={"user": user} if d.played_in_path else None,
                    query={
                        d.param("ids"): ",".join(chunk),
                        **({} if d.played_in_path else {d.param("userId"): user}),
                    },
                )
            except ServiceError as error:
                stopped = stopped or error.status not in _SKIPPED_USER
                return
            except UnexpectedAnswer:
                return
            for meta in _rows(answer, d.kind, instance):
                found = _id(d, meta.get("Id"))
                data = meta.get("UserData")
                mark = data.get("Played") if isinstance(data, dict) else None
                ticks = whole(data.get("PlaybackPositionTicks")) if isinstance(data, dict) else None
                if found in seen and isinstance(mark, bool) and ticks is not None and ticks >= 0:
                    seen[found].append((mark, not mark and ticks > 0))

    async with anyio.create_task_group() as group:
        for user in users.ids:
            for start in range(0, len(ids), IDS_PER_READ):
                group.start_soon(read, user, ids[start : start + IDS_PER_READ])
    return {
        i: (sum(m for m, _ in marks), len(marks), sum(p for _, p in marks))
        for i, marks in seen.items()
    }


def _verdict(users: _Users, played: int, read: int) -> bool | None:
    """Played by anyone: yes if a user read has it; no only if every user the server lists was
    read and none has it; else not known."""
    if played:
        return True
    if users.listed and users.total and read == users.total:
        return False
    return None


def _library_item(
    d: Dialect,
    meta: Mapping[str, Any],
    *,
    other: int | None,
    other_played: bool | None,
) -> LibraryItem:
    sources = meta.get("MediaSources")
    versions = (
        [_media(s) for s in sources if isinstance(s, dict)] if isinstance(sources, list) else []
    )
    sizes = [v.size_bytes for v in versions if v.size_bytes is not None]
    heights = [v.height for v in versions if v.height is not None]
    return LibraryItem(
        **_item(d, meta).model_dump(),
        size_bytes=sum(sizes) if sizes else None,
        height=max(heights) if heights else None,
        versions=len(versions),
        external_ids=_external_ids(meta),
        played_by_anyone=None,
        users_played=None,
        users_part_way=None,
        users_read=None,
        other_copies=other,
        other_copy_played=other_played,
    )


def whose_view(kind: str) -> str:
    """What an API key, which has no user, sees: said in the descriptions of the lists (#536)."""
    base = " Every item of the server, also those some users cannot see: the key has no user."
    if kind == "emby":
        return base + " (Emby's reference does not say this; it is read so, and not confirmed.)"
    return base


def _age(scan: _Scan | None) -> int | None:
    """Whole seconds since a kept scan was read, or None for one read for this call."""
    if scan is None:
        return None
    seconds = int(_clock() - scan.at)
    return seconds if seconds >= 1 else None


async def library_list(d: Dialect, context: ToolContext, arguments: LibraryInput) -> LibraryList:
    instance = choose_instance(context, d.kind, arguments.instance)
    kind = LIBRARY_TYPES[arguments.type]
    if arguments.played is not None and arguments.type not in _MARKED_TYPES:
        raise BadArguments(
            f"played: only a movie, episode or video has a mark of its own; a {arguments.type} "
            "has none, its parts do"
        )
    if arguments.played is not None and d.players_path is None:
        raise BadArguments(f"played: {d.label}'s users are not read")
    by, order = _SORTS[arguments.sort]
    query: dict[str, str | int] = {
        d.param("includeItemTypes"): kind,
        d.param("sortBy"): by,
        d.param("sortOrder"): order,
    }
    wanted = None if arguments.library_id is None else _scoped(d, arguments.library_id)
    scanning = (
        arguments.played in ("nobody", "somebody")
        or arguments.added_since is not None
        or arguments.added_before is not None
    )
    client = context.client(instance)
    users = _Users([], 0, False)
    scan: _Scan | None = None
    exact = True
    bound: Literal["at_most", "at_least", "not_known"] = "not_known"
    note: str | None = None
    played_set: set[str] = set()
    complete_users = 0
    try:
        if wanted is not None:
            named = _folders(d, await get_json(client, "libraries"), instance)
            if wanted not in {_id(d, f.get("ItemId")) for f in named}:
                raise NotFound(
                    f"{d.kind} instance {instance!r}: no library with that id; "
                    f"{d.kind}_libraries lists them"
                )
            query[d.param("parentId")] = wanted
        filtering = arguments.played in ("nobody", "somebody")
        if arguments.played is not None:
            users = await _users(d, client, instance)
        if filtering and not (users.listed and users.ids):
            raise UnexpectedAnswer(
                f"{d.kind} instance {instance!r}: the list of users could not be read, so "
                "which items nobody has played cannot be told"
            )
        if filtering:
            # Over the whole server, whatever the filter: a copy in another library counts.
            played_set, complete_users = await _played_ids(
                d,
                client,
                instance,
                users.ids,
                {d.param("includeItemTypes"): kind},
            )
        if scanning:
            scan = await _kept_scan(d, client, instance, kind, query, arguments)
            candidates = scan.ids
            if filtering:
                wanted_in = arguments.played == "somebody"
                candidates = [i for i in candidates if (i in played_set) == wanted_in]
                exact = False
                bound = "at_most" if arguments.played == "nobody" else "not_known"
                if not scan.complete:
                    bound = "not_known"
            elif not scan.complete:
                exact = False
                bound = "at_least"
            if not scan.complete:
                note = (
                    f"Only the first {scan.read} items of the library were read; the filter "
                    "may match more."
                )
            total = len(candidates)
            page_ids = candidates[arguments.offset : arguments.offset + arguments.limit]
            more = arguments.offset + len(page_ids) < total or (
                not scan.complete and len(page_ids) == arguments.limit
            )
            next_offset = arguments.offset + len(page_ids) if more and page_ids else None
            metas = await _details(d, client, instance, page_ids)
        else:
            answer = await _page(
                d,
                client,
                "library_page",
                {
                    **query,
                    d.param("startIndex"): arguments.offset,
                    d.param("limit"): arguments.limit,
                },
            )
            rows = _library_page(d, answer, instance, kind)[: arguments.limit]
            total, more = _window(d, answer, instance, arguments.offset, len(rows), arguments.limit)
            page_ids = [i for i in (_id(d, m.get("Id")) for m in rows) if i is not None]
            metas = {i: m for i, m in zip(page_ids, rows, strict=False)}
            next_offset = arguments.offset + len(rows) if more and rows else None
        marks: dict[str, tuple[int, int, int]] = {}
        everywhere: _Scan | None = None
        if arguments.played is not None and users.listed and page_ids:
            marks = await _marks_of(d, client, instance, users, page_ids)
        if filtering and page_ids:
            # Another copy may be in another library, outside the filter: look at the whole server.
            narrowed = (
                wanted is not None
                or arguments.added_since is not None
                or arguments.added_before is not None
            )
            everywhere = (
                scan
                if scan is not None and not narrowed
                else await _kept_scan(
                    d,
                    client,
                    instance,
                    kind,
                    {
                        d.param("includeItemTypes"): kind,
                        d.param("sortBy"): _SORTS["title"][0],
                        d.param("sortOrder"): _SORTS["title"][1],
                    },
                    arguments.model_copy(
                        update={"added_since": None, "added_before": None, "sort": "title"}
                    ),
                )
            )
    finally:
        with anyio.move_on_after(CLOSE_SECONDS, shield=True):
            await client.aclose()
    by_key: dict[str, list[str]] = {}
    if everywhere is not None and everywhere.complete:
        for found, ext in everywhere.keys.items():
            for key in ext:
                by_key.setdefault(key, []).append(found)
    items: list[LibraryItem] = []
    places: list[int] = []
    part_way_left_out = 0
    unread_left_out = 0
    for place, position in enumerate(page_ids, start=arguments.offset):
        meta = metas.get(position)
        if meta is None:
            continue
        copies: int | None = None
        copy_played: bool | None = None
        own_keys = everywhere.keys.get(position, ()) if everywhere is not None else ()
        if everywhere is not None and everywhere.complete and own_keys:
            # An item with no external id cannot be matched to a copy: that is not "no copy".
            twins = {o for key in own_keys for o in by_key.get(key, ())} - {position}
            copies = len(twins)
            copy_played = True if any(t in played_set for t in twins) else None
        built = _library_item(d, meta, other=copies, other_played=copy_played)
        if arguments.played is not None:
            played, read, part = marks.get(position, (0, 0, 0))
            verdict = _verdict(users, played, read)
            if filtering and verdict is None:
                unread_left_out += 1  # the name of the list says more than the item
                continue
            if arguments.played == "nobody" and (verdict is True or part):
                part_way_left_out += 1 if verdict is not True else 0
                continue
            if arguments.played == "somebody" and verdict is False:
                continue
            built = built.model_copy(
                update={
                    "played_by_anyone": verdict,
                    "users_played": played if read else None,
                    "users_part_way": part if read else None,
                    "users_read": read,
                }
            )
        items.append(built)
        places.append(place)
    if arguments.played is not None and not users.listed:
        note = "The list of users could not be read, so no mark was."
        exact = False
        bound = "not_known"
    read_users = min(
        [
            *(i.users_read or 0 for i in items),
            *([] if items else [complete_users if filtering else len(users.ids)]),
        ]
    )
    return LibraryList(
        instance=instance,
        type=arguments.type,
        library_id=arguments.library_id,
        played=arguments.played,
        total=total,
        exact_total=exact,
        total_bound=None if exact else bound,
        offset=arguments.offset,
        returned=len(items),
        truncated=next_offset is not None,
        next_offset=next_offset,
        users_total=users.total if arguments.played is not None else None,
        users_read=read_users if arguments.played is not None else None,
        left_out_unread=unread_left_out if filtering else None,
        left_out_part_way=part_way_left_out if arguments.played == "nobody" else None,
        scanned=scan.read if scan is not None else None,
        list_seconds_ago=_age(scan),
        items=items,
        note=note,
        places=places,
    ).made_by(d)


async def _details(
    d: Dialect, client: ServiceClient, instance: str, ids: list[str]
) -> dict[str, Mapping[str, Any]]:
    """The items of ``ids`` with their media, by id, in reads of at most :data:`IDS_PER_READ`."""
    found: dict[str, Mapping[str, Any]] = {}
    for start in range(0, len(ids), IDS_PER_READ):
        chunk = ids[start : start + IDS_PER_READ]
        answer = await get_json(client, "item", query={d.param("ids"): ",".join(chunk)})
        for meta in _rows(answer, d.kind, instance):
            key = _id(d, meta.get("Id"))
            if key in chunk and key is not None:
                found[key] = meta
    return found


# --- collections ---------------------------------------------------------------------------------


class Collection(ToolItem):
    collection_id: str | None = Field(description="The collection tool takes it")
    title: str | None
    items: int | None = Field(
        description="How many items it holds; null where the server does not say it (Emby does "
        "not send it through its item list), never 0 for that"
    )
    added: str | None


class Collections(MediaPage):
    items_field = "collections"
    counts_offset_rows = True

    collections: list[Collection]

    def text(self) -> str:
        lines = [f"{self._service} {self.instance}: {self.returned} of {self.total} collections"]
        lines.extend(
            f"{c.collection_id or '?'}: {c.title or '?'} "
            f"({c.items if c.items is not None else '?'} items)"
            for c in self.collections
        )
        return "\n".join(lines)


async def collections(d: Dialect, context: ToolContext, arguments: OffsetInput) -> Collections:
    instance = choose_instance(context, d.kind, arguments.instance)
    client = context.client(instance)
    try:
        answer = await _page(
            d,
            client,
            "collections",
            {d.param("limit"): arguments.limit, d.param("startIndex"): arguments.offset},
        )
    finally:
        await client.aclose()
    rows = _rows(answer, d.kind, instance)
    _checked_types(d, rows, ("BoxSet",), instance)
    found = [
        Collection(
            collection_id=_identifier(d, m.get("Id")),
            title=text(d.kind, "collection.title", m.get("Name")),
            items=_positive_or_zero(m.get("ChildCount")),
            added=when(m.get("DateCreated")),
        )
        for m in rows[: arguments.limit]
    ]
    total, more = _window(d, answer, instance, arguments.offset, len(found), arguments.limit)
    return Collections(
        instance=instance,
        total=total,
        returned=len(found),
        truncated=more,
        collections=found,
    ).made_by(d)


class CollectionInput(OffsetInput):
    collection_id: str


class CollectionItems(MediaPage):
    items_field = "items"
    counts_offset_rows = True

    collection_id: str
    items: list[Item]

    def text(self) -> str:
        lines = [
            f"{self._service} {self.instance}: {self.returned} of {self.total} in collection "
            f"{self.collection_id}"
        ]
        lines.extend(
            f"{i.item_id or '?'}: {_item_text(i)} ({i.type or '?'}, {i.year or '?'})"
            for i in self.items
        )
        return "\n".join(lines)


async def collection(
    d: Dialect, context: ToolContext, arguments: CollectionInput
) -> CollectionItems:
    instance = choose_instance(context, d.kind, arguments.instance)
    wanted = _scoped(d, arguments.collection_id)
    client = context.client(instance)
    try:
        parent = await get_json(client, "collection", query={d.param("ids"): wanted})
        found = [m for m in _rows(parent, d.kind, instance) if _id(d, m.get("Id")) == wanted]
        if not found:
            raise NotFound(f"{d.kind} instance {instance!r}: no collection with that id")
        if _kind_of(found[0].get("Type")) != "boxset":
            raise BadArguments(f"{d.kind} instance {instance!r}: that id is not a collection")
        promised = _positive_or_zero(found[0].get("ChildCount"))
        answer = await _page(
            d,
            client,
            "collection_items",
            {
                d.param("parentId"): wanted,
                d.param("limit"): arguments.limit,
                d.param("startIndex"): arguments.offset,
            },
        )
    finally:
        await client.aclose()
    rows = _rows(answer, d.kind, instance)
    if promised and not rows and arguments.offset == 0:
        raise UnexpectedAnswer(
            f"{d.kind} instance {instance!r}: the collection says it holds {promised} items "
            "and the server listed none"
        )
    members = [_item(d, m) for m in rows[: arguments.limit]]
    total, more = _window(d, answer, instance, arguments.offset, len(members), arguments.limit)
    return CollectionItems(
        instance=instance,
        collection_id=wanted,
        total=total,
        returned=len(members),
        truncated=more,
        items=members,
    ).made_by(d)


# --- sessions ------------------------------------------------------------------------------------


class Session(ToolItem):
    user: str | None = Field(description="The user's name on the server")
    person: str | None = Field(description=person_code.DESCRIPTION)
    item: Item
    state: str | None = Field(description="playing or paused")
    progress_percent: float | None
    transcoding: bool = Field(description="True if the server is transcoding it")
    play_method: str | None = Field(description="DirectPlay, DirectStream or Transcode")
    transcode_reasons: list[str] | None = Field(
        description="Why the server transcodes, as its TranscodingInfo names them (such as "
        "VideoCodecNotSupported or ContainerBitrateExceedsLimit). [] means the server lists "
        "none: a transcode with [] has no reason given (a bitrate cap gave none on a development "
        "Jellyfin 12.4 and Emby 4.10.3.0). null means MCParr read none: no TranscodingInfo, "
        "reasons that are not a list, or names of a form it does not read"
    )
    product: str | None = Field(description="The app playing it")
    device: str | None = Field(description="The device's name, hidden unless Masking shows it")
    live: bool | None = Field(
        description="True for live TV, False for a type that is not, None if the type is unknown"
    )


class Sessions(MediaOutput):
    instance: str
    count: int
    live_count: int = Field(description="Sessions of live TV, of all, not only those shown")
    live_unknown: int = Field(description="Sessions whose item has no type the server gives")
    sessions: list[Session]
    more_sessions: bool

    def text(self) -> str:
        live = f" ({self.live_count} live)" if self.live_count else ""
        lines = [f"{self._service} {self.instance}: {self.count} sessions{live}"]
        for s in self.sessions:
            progress = "?%" if s.progress_percent is None else f"{s.progress_percent:.0f}%"
            if s.live:
                progress = "live"
            lines.append(
                f"{s.user or '?'}: {_item_text(s.item)} ({s.state or '?'}, {progress}"
                + (", transcoding" if s.transcoding else "")
                + (
                    ": " + (", ".join(s.transcode_reasons) or "no reason given")
                    if s.transcoding and s.transcode_reasons is not None
                    else ""
                )
                + ")"
            )
        return "\n".join(lines)


def _live(playing: Mapping[str, Any]) -> bool | None:
    kind = _kind_of(playing.get("Type"))
    if kind in _LIVE:
        return True
    return False if kind in _NOT_LIVE or kind in _TYPES else None


def _progress(position: object, duration: object) -> float | None:
    at, total = whole(position), whole(duration)
    if at is None or at < 0 or not total or total < 0 or at > total:
        return None
    return round(100 * at / total, 1)


MAX_REASONS: Final = 30


def _reasons(info: object) -> list[str] | None:
    """The names in ``TranscodingInfo.TranscodeReasons``: a list of the server's own enum names
    (Jellyfin writes its flags enum as a list from 10.8, an array of names before; Emby's is an
    array of its enum). A number, a text or a name of another form is left out."""
    listed = info.get("TranscodeReasons") if isinstance(info, dict) else None
    if not isinstance(listed, list):
        return None
    named = (word(r, max_length=60) for r in listed if isinstance(r, str) and _REASON.fullmatch(r))
    found = list(dict.fromkeys(w for w in named if w))[:MAX_REASONS]
    # A list that holds entries and no name MCParr reads is not a list of none.
    return found if found or not listed else None


_REASON: Final = re.compile(r"[A-Z][A-Za-z]{2,59}")


def _session(d: Dialect, entry: Mapping[str, Any], playing: Mapping[str, Any]) -> Session:
    state = entry.get("PlayState")
    play = state if isinstance(state, dict) else {}
    method = word(play.get("PlayMethod"), max_length=20)
    live = _live(playing)
    paused = flag(play.get("IsPaused"))
    transcoding = (
        method == "Transcode"
        if method is not None
        else isinstance(entry.get("TranscodingInfo"), dict)
    )
    return Session(
        user=text(d.kind, "session.user", entry.get("UserName"), max_length=100),
        person=person_code.code(d.kind, entry.get("UserId")),
        item=_item(d, playing),
        state=None if paused is None else "paused" if paused else "playing",
        progress_percent=(
            None if live else _progress(play.get("PositionTicks"), playing.get("RunTimeTicks"))
        ),
        transcoding=transcoding,
        play_method=method,
        transcode_reasons=_reasons(entry.get("TranscodingInfo")),
        product=text(d.kind, "session.product", entry.get("Client"), max_length=100),
        device=device_text(d.kind, "session.device", entry.get("DeviceName"), max_length=100),
        live=live,
    )


async def playing_count(d: Dialect, client: ServiceClient) -> int:
    """How many sessions play something, paused or not: those with a ``NowPlayingItem``. It
    raises where an answer is not a list of sessions, each with that item, null or neither. An
    envelope around the list is no such answer: an empty one would read as idle."""
    rows = await get_json(client, "sessions")
    if not isinstance(rows, list) or not all(
        isinstance(row, dict)
        and any(key in row for key in _ROW_KEYS)
        and isinstance(row.get("NowPlayingItem"), dict | None)
        for row in rows
    ):
        raise unexpected(d.kind, client.instance)
    return sum(row.get("NowPlayingItem") is not None for row in rows)


async def sessions(d: Dialect, context: ToolContext, arguments: InstanceInput) -> Sessions:
    instance = choose_instance(context, d.kind, arguments.instance)
    client = context.client(instance)
    try:
        entries = _rows(await get_json(client, "sessions"), d.kind, instance)
    finally:
        await client.aclose()
    playing = [
        (e, e["NowPlayingItem"]) for e in entries if isinstance(e.get("NowPlayingItem"), dict)
    ]
    marks = [_live(p) for _, p in playing]
    declare(ValueKind.DISPLAY_NAME, (e.get("UserName") for e, _ in playing))
    return Sessions(
        instance=instance,
        count=len(playing),
        live_count=marks.count(True),
        live_unknown=marks.count(None),
        sessions=[_session(d, e, p) for e, p in playing[:MAX_SESSIONS]],
        more_sessions=len(playing) > MAX_SESSIONS,
    ).made_by(d)


# --- history -------------------------------------------------------------------------------------


class HistoryInput(InstanceInput):
    pages_by = "offset"
    item_id: str | None = Field(default=None, max_length=40, description="Only this item's stops")
    limit: int = Field(default=25, ge=1, le=MAX_HISTORY, description="Most plays (1 to 100)")
    offset: int = Field(
        default=0,
        ge=0,
        le=MAX_OFFSET,
        description="Log entries to skip, newest first: the next_offset of an earlier answer, "
        "to read further back. The log grows between two calls, so a newer entry shifts the "
        "rest and a play can come twice: compare each play's date with the last one you have",
    )


class Play(ToolItem):
    date: str | None = Field(description="When the play stopped (UTC)")
    user: str | None = Field(description="The user's name on the server")
    person: str | None = Field(description=person_code.DESCRIPTION)
    media_type: str | None = Field(description="video or audio, where the log says")
    item: Item | None = Field(description="What was played; null if the log does not name it")
    index: int | None = Field(default=None, exclude=True)


class History(MediaPage):
    items_field = "items"
    # No next_offset means the scan reached the log's end, whatever the stops it found.
    empty_page_is_the_end = True

    def past_end_note(self, arguments: ToolInput) -> str | None:
        # ``offset`` counts log entries here, so it is plays that this page lacks, not rows.
        said = super().past_end_note(arguments)
        return said.replace("No row is", "No play is", 1) if said else None

    scanned: int = Field(description="Log entries read, newest first, of every kind")
    oldest_entry: str | None = Field(description="The date of the oldest entry read (UTC)")
    next_offset: int | None = Field(
        description="The offset that reads on from the last play shown, further back in the log; "
        "null when the log has no more entries"
    )
    log_days: int | None = Field(
        description="How many days the app keeps its log by default; null where that is not "
        "known. An administrator may have set another number"
    )
    names_unread: int = Field(
        description="Plays whose user's name was not read because the call reads at most 25 "
        "users by name (a user the server no longer has is not counted)"
    )
    items: list[Play]

    def first(self, count: int) -> Self:
        """Cut to ``count`` plays: the log is read on from the oldest entry left out, which is
        the oldest of those cut and of those left out before (a play read twice is better than
        one never read). A play that does not know its place gives no place to read on from."""
        places = [p.index for p in self.items[count:]]
        shorter = super().first(count)
        if any(place is None for place in places):
            return shorter.model_copy(update={"next_offset": None})
        known = [place for place in places if place is not None]
        if self.next_offset is not None:
            known.append(self.next_offset)
        return shorter.model_copy(update={"next_offset": min(known)})

    def text(self) -> str:
        lines = [f"{self._service} {self.instance}: {self.returned} of {self.total} stops"]
        for p in self.items:
            what = _item_text(p.item) if p.item is not None else "(item not named)"
            lines.append(f"{p.date or '?'}: {p.user or '?'} stopped {what}")
        lines.extend(self.own_notes())
        return "\n".join(lines)

    def own_notes(self) -> list[str]:
        keeps = (
            f"the app keeps {self.log_days} days of log by default"
            if self.log_days is not None
            else "how long the app keeps its log is not known"
        )
        said = [
            f"Read {self.scanned} log entries back to {self.oldest_entry or '?'}; {keeps}. "
            "Every stop is logged, also one after a few seconds."
        ]
        if self.names_unread:
            said.append(f"{self.names_unread} plays have no user name: the cap on names was met.")
        if self.next_offset is not None:
            said.append("The log was not read to its end: older entries follow.")
        return said


@dataclass(frozen=True)
class _Stop:
    date: str | None
    user: str | None
    item: str | None
    media_type: str | None
    # Where the entry stands in the log, newest first: what ``offset`` counts.
    index: int = 0


def _moment(value: str | None) -> datetime:
    """A time ``when()`` wrote, to compare as a time (its fraction may have any length)."""
    try:
        return datetime.fromisoformat(value) if value else _EPOCH
    except ValueError:
        return _EPOCH


_EPOCH: Final = datetime.min.replace(tzinfo=UTC)


def _stop(d: Dialect, entry: Mapping[str, Any]) -> _Stop | None:
    kind = entry.get("Type")
    if not isinstance(kind, str) or kind not in d.stop_types:
        return None
    user = entry.get("UserId")
    if isinstance(user, int) and not isinstance(user, bool) and user > 0:
        user = str(user)
    if not isinstance(user, str) or not user.replace("-", "").strip("0"):
        return None
    return _Stop(
        date=when(entry.get("Date")),
        user=user.replace("-", "").lower(),
        item=_id(d, entry.get("ItemId")),
        media_type=d.stop_types[kind],
    )


MAX_USERS: Final = 25


def _is_number(user: str) -> bool:
    return user.isascii() and user.isdigit() and len(user) <= 12


async def _names(
    d: Dialect, client: ServiceClient, instance: str, users: Sequence[str]
) -> tuple[dict[str, str], set[str], dict[str, str]]:
    """The names of the users the log names, never a user's other fields. A user the log names
    with a whole number is read by that number (at most :data:`MAX_USERS` of them, and one the
    server no longer has has no name); any other id is looked up in the one list of users. The
    second value is the users that were not read because of the cap. The third is the account id
    (the user's ``Id``) of each user that was read by its number, for the person's code: a log
    that names a user by a number (Emby's) has the GUID only in that read."""
    names: dict[str, str] = {}
    accounts: dict[str, str] = {}
    unread: set[str] = set()
    distinct = list(dict.fromkeys(users))
    if d.user_path is not None:
        numbered = [u for u in distinct if _is_number(u)]
        unread = set(numbered[MAX_USERS:])
        for user in numbered[:MAX_USERS]:
            try:
                answer = as_dict(
                    await get_json(client, "user", path={"user": int(user)}), d.kind, instance
                )
            except ServiceError as error:
                if error.status == 404:
                    continue
                raise
            if isinstance(answer.get("Name"), str):
                names[user] = answer["Name"]
            if isinstance(answer.get("Id"), str):
                accounts[user] = answer["Id"]
    others = [u for u in distinct if not (d.user_path is not None and _is_number(u))]
    if others and d.users_path is not None:
        for entry in _rows(await get_json(client, "users"), d.kind, instance):
            key, name = entry.get("Id"), entry.get("Name")
            if isinstance(key, str) and isinstance(name, str):
                names[key.replace("-", "").lower()] = name
    return names, unread, accounts


async def _played(
    d: Dialect, client: ServiceClient, instance: str, ids: Sequence[str]
) -> dict[str, Mapping[str, Any]]:
    """The items the log names, by id: ``ids`` in reads of at most :data:`IDS_PER_READ`. An item
    the answer holds that was not asked for is left out."""
    found: dict[str, Mapping[str, Any]] = {}
    for start in range(0, len(ids), IDS_PER_READ):
        chunk = ids[start : start + IDS_PER_READ]
        answer = await get_json(client, "by_ids", query={d.param("ids"): ",".join(chunk)})
        for meta in _rows(answer, d.kind, instance):
            key = _id(d, meta.get("Id"))
            if key in chunk and key is not None:
                found[key] = meta
    return found


async def history(d: Dialect, context: ToolContext, arguments: HistoryInput) -> History:
    instance = choose_instance(context, d.kind, arguments.instance)
    wanted = None if arguments.item_id is None else _scoped(d, arguments.item_id)
    stops: list[_Stop] = []
    scanned, logged = 0, 0
    seen: set[str] = set()
    oldest: str | None = None
    received = arguments.offset
    client = context.client(instance)
    try:
        for _ in range(ACTIVITY_PAGES if wanted is None else ACTIVITY_PAGES_FOR_ITEM):
            answer = await get_json(
                client,
                "activity",
                query={
                    d.param("limit"): ACTIVITY_PAGE,
                    # Where the last page ended, not a multiple of the page: a server may send
                    # fewer rows than asked for (Jellyfin 12.4 did) with more behind them.
                    d.param("startIndex"): received,
                },
            )
            rows = _rows(answer, d.kind, instance)
            fresh: list[tuple[int, dict[str, Any]]] = []
            for position, entry in enumerate(rows, start=received):
                # A page may repeat an entry that a newer one pushed down: it counts once.
                key = entry.get("Id")
                if isinstance(key, (int, str)) and not isinstance(key, bool):
                    if str(key) in seen:
                        continue
                    seen.add(str(key))
                fresh.append((position, entry))
            received += len(rows)
            entries = fresh
            for _, entry in entries:
                logged_at = when(entry.get("Date"))
                if logged_at is not None and (
                    oldest is None or _moment(logged_at) < _moment(oldest)
                ):
                    oldest = logged_at
            scanned += len(entries)
            logged = _total(answer, received)
            stops.extend(
                replace(s, index=position)
                for position, entry in entries
                if (s := _stop(d, entry)) is not None and (wanted is None or s.item == wanted)
            )
            if not rows or received >= logged or len(stops) >= arguments.limit:
                break
        stops.sort(key=lambda s: _moment(s.date), reverse=True)
        shown = stops[: arguments.limit]
        # Where to read on from: the oldest stop left out of this answer, else the end of what was
        # read. A stop read but not shown is read again by the next call, never skipped.
        left_out = [s.index for s in stops[arguments.limit :]]
        resume = min(left_out) if left_out else received
        names, unread, accounts = (
            await _names(d, client, instance, [s.user for s in shown if s.user])
            if shown
            else ({}, set(), {})
        )
        ids = list(dict.fromkeys(s.item for s in shown if s.item is not None))
        items = await _played(d, client, instance, ids) if ids else {}
    finally:
        await client.aclose()
    declare(ValueKind.DISPLAY_NAME, (names.get(s.user or "") for s in shown))
    plays = [
        Play(
            date=s.date,
            user=text(d.kind, "play.user", names.get(s.user or ""), max_length=100),
            person=person_code.code(d.kind, accounts.get(s.user or "", s.user)),
            media_type=word(s.media_type, max_length=10),
            item=_item(d, items[s.item]) if s.item in items else None,
            index=s.index,
        )
        for s in shown
    ]
    return History(
        instance=instance,
        total=len(stops),
        returned=len(plays),
        truncated=len(stops) > len(plays) or received < logged,
        scanned=scanned,
        oldest_entry=oldest,
        next_offset=resume if resume < logged else None,
        log_days=d.log_days,
        names_unread=sum(1 for s in shown if s.user in unread),
        items=plays,
    ).made_by(d)


# --- tasks ---------------------------------------------------------------------------------------


class Task(ToolItem):
    name: str | None
    key: str | None
    category: str | None
    state: str | None = Field(description="Idle, Running or Cancelling")
    progress_percent: float | None
    last_status: str | None = Field(description="Completed, Failed, Cancelled or Aborted")
    last_ended: str | None = Field(description="When it last ended (UTC)")


class Tasks(MediaPage):
    items_field = "tasks"

    tasks: list[Task]

    def text(self) -> str:
        lines = [f"{self._service} {self.instance}: {self.returned} of {self.total} tasks"]
        lines.extend(
            f"{t.name or '?'}: {t.state or '?'}, last {t.last_status or 'never run'}"
            f"{' ' + t.last_ended if t.last_ended else ''}"
            for t in self.tasks
        )
        return "\n".join(lines)


def _task(d: Dialect, meta: Mapping[str, Any]) -> Task:
    last = meta.get("LastExecutionResult")
    result = last if isinstance(last, dict) else {}
    progress = number(meta.get("CurrentProgressPercentage"))
    return Task(
        name=text(d.kind, "task.name", meta.get("Name"), max_length=100),
        key=word(meta.get("Key"), max_length=60),
        category=text(d.kind, "task.category", meta.get("Category"), max_length=100),
        state=word(meta.get("State"), max_length=20),
        progress_percent=round(progress, 1)
        if progress is not None and 0 <= progress <= 100
        else None,
        last_status=word(result.get("Status"), max_length=20),
        last_ended=when(result.get("EndTimeUtc")),
    )


async def tasks(d: Dialect, context: ToolContext, arguments: PagedInput) -> Tasks:
    instance = choose_instance(context, d.kind, arguments.instance)
    client = context.client(instance)
    try:
        rows = _rows(await get_json(client, "tasks"), d.kind, instance)
    finally:
        await client.aclose()
    # The filter is in the request; one that came all the same is a hidden task: left out.
    visible = [t for t in rows if t.get("IsHidden") is not True]
    found = [_task(d, t) for t in visible[: arguments.limit]]
    return Tasks(
        instance=instance,
        total=len(visible),
        returned=len(found),
        truncated=len(visible) > len(found),
        tasks=found,
    ).made_by(d)


# --- the tools -----------------------------------------------------------------------------------


def inputs(d: Dialect) -> tuple[type[ItemInput], type[RecentInput], type[CollectionInput]]:
    """The tools' input models for ``d``: each takes an id as the dialect writes ids."""
    pattern = f"^{d.item_id.pattern}$"
    required: Any = (str, Field(pattern=pattern, max_length=40, description=d.item_id_text))
    optional: Any = (
        str | None,
        Field(default=None, pattern=pattern, max_length=40, description=d.item_id_text),
    )
    return (
        create_model(f"{d.label}ItemInput", __base__=ItemInput, item_id=required),
        create_model(f"{d.label}RecentInput", __base__=RecentInput, library_id=optional),
        create_model(f"{d.label}CollectionInput", __base__=CollectionInput, collection_id=required),
    )


def library_inputs(d: Dialect) -> type[LibraryInput]:
    """The library tool's input model for ``d``, with ``library_id`` as ``d`` writes ids."""
    optional: Any = (
        str | None,
        Field(
            default=None,
            pattern=f"^{d.item_id.pattern}$",
            max_length=40,
            description=f"Only this library (an id {d.kind}_libraries lists): {d.item_id_text}",
        ),
    )
    return create_model(f"{d.label}LibraryInput", __base__=LibraryInput, library_id=optional)


def history_inputs(d: Dialect) -> type[HistoryInput]:
    """The history tool's input model for ``d``, whose ``item_id`` is an id as ``d`` writes it."""
    optional: Any = (
        str | None,
        Field(
            default=None,
            pattern=f"^{d.item_id.pattern}$",
            max_length=40,
            description=f"Only this item's stops (an id {d.kind}_item takes): {d.item_id_text}. "
            "The log has no filter for it, so MCParr reads up to 10 pages of 200 entries and keeps "
            "the item's stops; the answer says how far back that reached (oldest_entry) and "
            "gives next_offset to go on",
        ),
    )
    return create_model(f"{d.label}HistoryInput", __base__=HistoryInput, item_id=optional)


def tools(d: Dialect, *, extra: Mapping[str, str] | None = None) -> tuple[ToolSpec, ...]:
    """The eight tools of a kind, named ``<kind>_<thing>``. ``extra`` adds a sentence to the
    description of the tool it is named for, where that server differs."""
    notes = extra or {}
    item_input, recent_input, collection_input = inputs(d)
    history_input = history_inputs(d)

    def described(name: str, base: str) -> str:
        return f"{base} {notes[name]}" if name in notes else base

    label, kind = d.label, d.kind
    return (
        ToolSpec(
            name=f"{kind}_libraries",
            title=f"{label} libraries",
            description=described(
                "libraries",
                f"{label}'s libraries: each one's id (for {kind}_recent), name, type and whether "
                "it is being scanned. No folder paths.",
            ),
            service=kind,
            input_model=InstanceInput,
            output_model=Libraries,
            run=partial(libraries, d),
            requests=("libraries",),
        ),
        ToolSpec(
            name=f"{kind}_recent",
            title=f"{label} recently added",
            description=described(
                "recent",
                f"What {label} added most recently (films, episodes, albums and home videos), "
                f"newest first, from all libraries or one (an id {kind}_libraries lists): each "
                f"item's id (for {kind}_item), title, show, season and episode, and when it "
                f"was added. Items added at the same moment have no fixed order, so reading on may "
                "repeat or miss one." + whose_view(kind) + " "
                f"{NO_PLAY_DATA} {kind}_item says whether any user has played an item.",
            ),
            service=kind,
            input_model=recent_input,
            output_model=Recent,
            run=partial(recent, d),
            requests=("libraries", "recent"),
        ),
        ToolSpec(
            name=f"{kind}_library",
            title=f"{label} library",
            description=described(
                "library",
                f"{label}'s library as a list, in pages, with the totals: movies (the default), "
                "series, episodes, albums or videos, newest added first or by title, from all "
                f"libraries or one (an id {kind}_libraries lists), narrowed by `added_since` and "
                "`added_before`. Each item: id, title, year, when it was added, its size and its "
                "height in pixels (2160 is 4K), its external ids. With `played` it reads every "
                "user the server lists (at most 25) and says for each item whether any user "
                "has it marked as played (`show`), or lists only the items nobody has played "
                "(`nobody`) or somebody has (`somebody`). `nobody` is said only when every user "
                "was read: an item whose mark could not be read for every user is not known as "
                "unplayed, and another copy of a title in another folder is another item with its "
                "own mark (`other_copies` counts those). Without `played` the list says nothing of "
                "plays: never call something unwatched from it. No file paths. "
                "A mark set by hand counts as played; a play of a few seconds leaves none, and a "
                "film somebody is part way through is left out of `nobody`." + whose_view(kind),
            ),
            service=kind,
            input_model=library_inputs(d),
            output_model=LibraryList,
            run=partial(library_list, d),
            requests=(
                "libraries",
                "library_page",
                "library_ids",
                "item",
                *(("players", "played", "played_list") if d.players_path is not None else ()),
            ),
        ),
        ToolSpec(
            name=f"{kind}_item",
            title=f"{label} item",
            description=described(
                "item",
                f"One {label} item by id: its title, type, year, external ids and, for each "
                "version of its media, running time, size, container, video codec, size in "
                "pixels and bitrates. It also says whether any user has it marked as played "
                "on the server (played_by_anyone, with how many users, no names): that mark "
                "covers plays the history tools no longer list, and null means not known, "
                "never not played. Read from the database without a refresh; no file paths.",
            ),
            service=kind,
            input_model=item_input,
            output_model=ItemDetail,
            run=partial(item, d),
            requests=("item", *(("players", "played") if d.players_path is not None else ())),
        ),
        ToolSpec(
            name=f"{kind}_collections",
            title=f"{label} collections",
            description=described(
                "collections",
                f"{label}'s collections (box sets): each one's id (for {kind}_collection), "
                "title and how many items it holds." + whose_view(kind),
            ),
            service=kind,
            input_model=OffsetInput,
            output_model=Collections,
            run=partial(collections, d),
            requests=("collections",),
        ),
        ToolSpec(
            name=f"{kind}_collection",
            title=f"{label} collection",
            description=described(
                "collection",
                f"The items in one {label} collection, by its id: each one's id, type, title, "
                "show, season and episode, and year. No file paths." + whose_view(kind),
            ),
            service=kind,
            input_model=collection_input,
            output_model=CollectionItems,
            run=partial(collection, d),
            requests=("collection", "collection_items"),
        ),
        ToolSpec(
            name=f"{kind}_sessions",
            title=f"{label} sessions",
            description=described(
                "sessions",
                f"What {label} is playing now: for each session the user's name, the item, "
                "paused or playing, progress, how it is played (direct or transcoded), the app, "
                "and whether it is live TV, with a count of live sessions. A live session has "
                "no progress. No addresses or user ids; a device's name is hidden unless Masking "
                "shows it. For the live TV side, pair it with threadfin_status. "
                + person_code.SENTENCE,
            ),
            service=kind,
            input_model=InstanceInput,
            output_model=Sessions,
            run=partial(sessions, d),
            requests=("sessions",),
        ),
        ToolSpec(
            name=f"{kind}_history",
            title=f"{label} history",
            description=described(
                "history",
                f"Who stopped playing what on {label}, newest first, from its activity log: "
                "when, the user's name, the kind of play and the item. The log has every stop, "
                "also one after a few seconds, so a stop is not a play watched to its end. The "
                "answer "
                "says how far back the log reached and how long the app keeps it, and gives "
                "next_offset to read further back. With item_id it keeps one item's stops only. "
                "The log's own sentences, which name the device, are never read. "
                f"{NOT_SHOWN_AS_PLAYED} {kind}_item says whether any "
                f"user has an item marked as played. {person_code.SENTENCE}",
            ),
            service=kind,
            input_model=history_input,
            output_model=History,
            run=partial(history, d),
            requests=(
                "activity",
                *(("users",) if d.users_path is not None else ()),
                *(("user",) if d.user_path is not None else ()),
                "by_ids",
            ),
        ),
        ToolSpec(
            name=f"{kind}_tasks",
            title=f"{label} scheduled tasks",
            description=described(
                "tasks",
                f"{label}'s scheduled tasks (library scans, cleanups): each one's name, key, "
                "category, whether it is running and how far it has got, and how and when it "
                "last ended. Error text is never returned.",
            ),
            service=kind,
            input_model=PagedInput,
            output_model=Tasks,
            run=partial(tasks, d),
            requests=("tasks",),
        ),
    )
