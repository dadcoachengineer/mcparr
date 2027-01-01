"""Plex Media Server (PRD sections 4 and 5): libraries, recently added, one item, sessions, and
collections.

Plex's API is documented at developer.plex.tv/pms (read 2026-12-16), with the community OpenAPI
description ``LukeHagar/plex-api-spec`` (MIT) and python-plexapi (BSD-3-Clause) read for facts
only. The token goes in the ``X-Plex-Token`` header, never a URL, and ``Accept: application/json``
asks for JSON (the default is XML). Plex has no read-only token: a transient token
(``/security/token``) has the caller's own access, and the server owner's token can change
everything. Several of Plex's side-effecting requests are GETs (a section's ``refresh``,
``optimize`` and ``emptyTrash``; ``/:/scrobble``), so each request is pinned by its exact path,
with an id only as a whole number (PRD R1):

- ``GET /identity`` (the probe's version; it needs no token) and ``GET /library/sections`` (the
  probe's check of the token, and ``plex_libraries``);
- ``GET /library/recentlyAdded`` and ``GET /library/sections/{id}/recentlyAdded``, paged by
  ``X-Plex-Container-Start`` and ``X-Plex-Container-Size``;
- ``GET /library/metadata/{id}`` with ``skipRefresh=1`` pinned: without it Plex may refresh the
  item from its local media and analyse it as it answers (``skipRefresh`` defaults to false), and
  with ``includeGuids=1`` for its external ids. No parameter that checks files, refreshes,
  augments or reaches a provider is ever sent;
- ``GET /status/sessions`` (the server owner's token: the OpenAPI description marks it admin only).
- ``GET /library/sections/{id}/collections`` and ``GET /library/collections/{id}/items`` (a
  collection's members), paged like the rest; ``PUT`` on the second adds items, and is never sent.

Live TV: a session is live if its ``/status/sessions`` entry has ``live`` of 1. Read as python-
plexapi (BSD-3-Clause, ``base.py``, ``PlexSession``) reads it; Plex's own description does not
list it, and neither it nor python-plexapi says what a session that is not live carries (python-
plexapi takes a missing ``live`` as false, which MCParr does not: a missing field is ``None``).
Plex's description names no channel on a session, so none is returned.

Never returned: file and folder paths (``Part.file``, ``Location.path``), players' addresses
(``address``, ``remotePublicAddress``), machine ids, user ids and avatars, and the
plex.tv account name. A user is named by their display name only.
A player's ``title``, the name of the device, is returned as ``device`` and is hidden unless the
Device names setting shows it.

Whether an item is matched is read from its GUID's scheme (``plex://`` and a legacy
``com.plexapp.agents.<agent>://`` matched; ``local://`` and ``com.plexapp.agents.none://`` not).
Plex documents only the ``plex://`` form, so this is a heuristic, and the tool says so. An item has
no agent of its own: its library section's is reported.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime
from typing import Annotated, Any, Final, Literal

import anyio
from pydantic import BaseModel, ConfigDict, Field

from mcparr import person_code
from mcparr.config import KindSchema
from mcparr.kinds.base import Probe, ServiceKind, clean_version
from mcparr.kinds.common import (
    NO_PLAY_DATA,
    InstanceInput,
    Paged,
    RatingKeyNumber,
    TitleIds,
    as_dict,
    as_list,
    choose_instance,
    device_text,
    flag,
    fold,
    get_json,
    ids_from_guids,
    marked,
    number,
    plain_word,
    text,
    unexpected,
    whole,
    word,
)
from mcparr.kinds.servarr import OffsetInput
from mcparr.masking_policy import ValueKind
from mcparr.outbound.client import ServiceClient
from mcparr.outbound.rules import RequestList, RequestRule
from mcparr.safety.shown import declare, fixed
from mcparr.tools.registry import (
    NotFound,
    ToolContext,
    ToolItem,
    ToolOutput,
    ToolSpec,
    UnexpectedAnswer,
)

KIND: Final = "plex"
MAX_LIBRARIES: Final = 200
MAX_SESSIONS: Final = 100
MAX_EXTERNAL_IDS: Final = 10
MAX_MEDIA: Final = 5
CLOSE_SECONDS: Final = 5.0

_PAGE: Final = {"X-Plex-Container-Start": "0"}
_SIZE: Final = frozenset({"X-Plex-Container-Size"})
# Where a page starts and how long it is: the lists that read on take both.
_WINDOW: Final = frozenset({"X-Plex-Container-Size", "X-Plex-Container-Start"})
REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        RequestRule("identity", "GET", "/identity"),
        RequestRule("sections", "GET", "/library/sections"),
        RequestRule("recent", "GET", "/library/recentlyAdded", free_query=_WINDOW),
        RequestRule(
            "section_recent",
            "GET",
            "/library/sections/{section:int}/recentlyAdded",
            free_query=_WINDOW,
        ),
        RequestRule(
            "item",
            "GET",
            "/library/metadata/{item:int}",
            fixed_query={"skipRefresh": "1", "includeGuids": "1"},
        ),
        RequestRule("sessions", "GET", "/status/sessions"),
        RequestRule(
            "collections",
            "GET",
            "/library/sections/{section:int}/collections",
            free_query=_WINDOW,
        ),
        RequestRule(
            "collection_items",
            "GET",
            "/library/collections/{collection:int}/items",
            free_query=_WINDOW,
        ),
        # A section's items whose title holds a text (a "contains" filter), for stack_find.
        RequestRule(
            "titles",
            "GET",
            "/library/sections/{section:int}/all",
            fixed_query={**_PAGE, "includeGuids": "1"},
            free_query=frozenset({"title", "X-Plex-Container-Size"}),
        ),
        RequestRule(
            "albums",
            "GET",
            "/library/sections/{section:int}/all",
            fixed_query={**_PAGE, "type": "9", "includeGuids": "1"},
            free_query=frozenset({"title", "X-Plex-Container-Size"}),
        ),
    ),
)


class NoOptions(BaseModel):
    model_config = ConfigDict(extra="forbid")


SCHEMA: Final = KindSchema(
    name=KIND,
    credential_parts=frozenset({"token"}),
    required_parts=frozenset({"token"}),
    options=NoOptions,
)


def headers(credentials: Mapping[str, str]) -> Mapping[str, str]:
    return {"X-Plex-Token": credentials["token"], "Accept": "application/json"}


def _container(value: object, instance: str) -> dict[str, Any]:
    return as_dict(as_dict(value, KIND, instance).get("MediaContainer"), KIND, instance)


def _items(container: Mapping[str, Any], key: str, instance: str) -> list[dict[str, Any]]:
    """A container's children: Plex leaves the key out when there are none."""
    return [i for i in as_list(container.get(key, []), KIND, instance) if isinstance(i, dict)]


def _window(arguments: OffsetInput) -> dict[str, str | int]:
    """The query of a page of a list that reads on: where it starts and how long it is."""
    return {"X-Plex-Container-Size": arguments.limit, "X-Plex-Container-Start": arguments.offset}


def _total_of(
    container: Mapping[str, Any],
    metadata: list[dict[str, Any]],
    arguments: OffsetInput,
    instance: str,
) -> tuple[int, bool]:
    """How many rows the list has, and whether rows follow this page.

    A container that says where it starts (``offset``) at another place than the one asked for is
    refused: a server that ignored the start would send the first page again, and reading on
    would count its rows twice. So is a page that reaches past Plex's own total (``totalSize``, of
    the whole list), which is the sign of the same fault. With no ``totalSize``, a page that is
    full may be followed by more, and says so.
    """
    started = _id(container.get("offset"))
    if started is not None and started != arguments.offset:
        raise UnexpectedAnswer(
            f"{KIND} instance {instance!r}: the answer starts at another place than the one "
            "asked for, so the server did not apply the start"
        )
    reported = _id(container.get("totalSize"))
    reached = arguments.offset + len(metadata) if metadata else 0
    if reported is not None:
        if reached > reported:
            raise UnexpectedAnswer(
                f"{KIND} instance {instance!r}: the page reaches item {reached}, past Plex's own "
                f"total of {reported}, so the start was not applied"
            )
        return reported, bool(metadata) and reached < reported
    return reached, len(metadata) >= arguments.limit


async def probe(client: ServiceClient) -> Probe:
    """The version from ``/identity``, which needs no token; then a read that does, to test it."""
    identity = _container(await get_json(client, "identity"), client.instance)
    _container(await get_json(client, "sections"), client.instance)
    return Probe(version=clean_version(identity.get("version")))


def _one(value: object) -> dict[str, Any]:
    """A child element: an object, or (as Plex writes some) a list of one."""
    if isinstance(value, list) and value and isinstance(value[0], dict):
        return value[0]
    return value if isinstance(value, dict) else {}


def _id(value: object) -> int | None:
    """An id Plex sends as a number or a string of digits (``ratingKey``, a section's ``key``)."""
    if isinstance(value, str) and value.isascii() and value.isdigit() and len(value) <= 12:
        return int(value)
    found = whole(value)
    return found if found is not None and found >= 0 else None


def _epoch(value: object) -> str | None:
    """A time Plex keeps in Unix seconds, as ISO 8601 UTC."""
    seconds = _id(value)
    if seconds is None or seconds > 32503680000:  # the year 3000
        return None
    return datetime.fromtimestamp(seconds, UTC).isoformat().replace("+00:00", "Z")


_AGENT: Final = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")
_GUID: Final = re.compile(r"[a-z][a-z0-9.]{0,59}://[A-Za-z0-9._~/:?=&%-]{1,200}")
_EXTERNAL: Final = re.compile(r"(?:imdb|tmdb|tvdb)://[A-Za-z0-9._-]{1,40}")


def _agent(value: object) -> str | None:
    return fixed(value if isinstance(value, str) and _AGENT.fullmatch(value) else None)


def _guid(value: object) -> str | None:
    """As Plex wrote it, to read the match from: what is shown is ``fixed()`` of it."""
    return value if isinstance(value, str) and _GUID.fullmatch(value) else None


type Match = Literal["matched", "unmatched"]


def _match(guid: str | None) -> Match | None:
    """Matched or not, from the GUID's scheme (a heuristic; see the module's notes)."""
    if guid is None:
        return None
    scheme = guid.split("://", 1)[0]
    if scheme in ("local", "com.plexapp.agents.none"):
        return "unmatched"
    if scheme == "plex" or scheme.startswith("com.plexapp.agents."):
        return "matched"
    return None


# --- what the item tools share -------------------------------------------------------------------


class Item(ToolItem):
    rating_key: int | None = Field(description="Plex's id for the item: plex_item takes it")
    type: str | None = Field(description="movie, show, season, episode, artist, album, track...")
    title: str | None
    show: str | None = Field(description="The show or artist, for an episode, season or track")
    season: int | None
    episode: int | None
    year: int | None
    library: str | None
    added: str | None = Field(description="When Plex added it (UTC)")


def _item(meta: Mapping[str, Any]) -> Item:
    kind = plain_word(meta.get("type"), max_length=20)
    numbered = kind in ("episode", "track")
    show = meta.get("grandparentTitle") if numbered else None
    if kind in ("season", "album"):
        show = meta.get("parentTitle")
    return Item(
        rating_key=_id(meta.get("ratingKey")),
        type=word(kind, max_length=20),
        title=text(KIND, "item.title", meta.get("title")),
        show=text(KIND, "item.show", show),
        season=_id(meta.get("parentIndex")) if numbered else _season(kind, meta),
        episode=_id(meta.get("index")) if numbered else None,
        year=_id(meta.get("year")),
        library=text(KIND, "item.library", meta.get("librarySectionTitle"), max_length=100),
        added=_epoch(meta.get("addedAt")),
    )


def _season(kind: str | None, meta: Mapping[str, Any]) -> int | None:
    return _id(meta.get("index")) if kind in ("season", "album") else None


def _item_text(item: Item) -> str:
    number = ""
    if item.season is not None and item.episode is not None:
        number = f" S{item.season:02d}E{item.episode:02d}"
    title = item.title or "(unknown)"
    return f"{item.show} -{number} {title}" if item.show else title


# --- plex_libraries ------------------------------------------------------------------------------


class Library(ToolItem):
    section_id: int | None = Field(description="plex_recent takes it")
    title: str | None
    type: str | None = Field(description="movie, show, artist or photo")
    agent: str | None
    scanner: str | None
    language: str | None
    refreshing: bool | None = Field(description="True while Plex is scanning it")
    updated: str | None
    scanned: str | None


class Libraries(ToolOutput):
    instance: str
    libraries: list[Library]
    more_libraries: bool

    def text(self) -> str:
        lines = [f"{KIND} {self.instance}: {len(self.whole().libraries)} libraries"]
        lines.extend(
            f"{lib.section_id}: {lib.title or '?'} ({lib.type or '?'}, {lib.agent or '?'})"
            for lib in self.libraries
        )
        return "\n".join(lines)


def _library(section: Mapping[str, Any]) -> Library:
    return Library(
        section_id=_id(section.get("key")),
        title=text(KIND, "library.title", section.get("title"), max_length=100),
        type=word(section.get("type"), max_length=20),
        agent=_agent(section.get("agent")),
        scanner=word(section.get("scanner"), max_length=60),
        language=word(section.get("language"), max_length=20),
        refreshing=flag(section.get("refreshing")),
        updated=_epoch(section.get("updatedAt")),
        scanned=_epoch(section.get("scannedAt")),
    )


async def _sections(client: ServiceClient) -> list[dict[str, Any]]:
    return _items(
        _container(await get_json(client, "sections"), client.instance),
        "Directory",
        client.instance,
    )


async def libraries(context: ToolContext, arguments: InstanceInput) -> Libraries:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)
    try:
        sections = await _sections(client)
    finally:
        await client.aclose()
    return Libraries(
        instance=instance,
        libraries=[_library(s) for s in sections[:MAX_LIBRARIES]],
        more_libraries=len(sections) > MAX_LIBRARIES,
    )


# --- titles, for stack_find --------------------------------------------------------------------

# Which sections are read, and how: a music section's titles are read as albums (type 9), where an
# audiobook library keeps its books.
TITLE_RULES: Final[Mapping[str, str]] = {"movie": "titles", "show": "titles", "artist": "albums"}


def _holds(meta: Mapping[str, Any], wanted: str) -> bool:
    titles = (meta.get("title"), meta.get("originalTitle"), meta.get("titleSort"))
    return any(isinstance(t, str) and wanted in fold(t) for t in titles)


class FoundItem(Item, TitleIds):
    """An item ``stack_find`` found, with the ids in the ``Guid`` list of the section's answer."""


async def find_titles(
    context: ToolContext, instance: str, wanted: str, limit: int
) -> tuple[list[FoundItem], bool]:
    """Movies, shows and albums whose title holds ``wanted``, and whether there were more.

    Plex filters each section by title; every item is checked again here, since the media query
    language uses a comma for "or", so a comma in the title may widen what Plex returns.
    """
    folded = fold(wanted)
    found: list[FoundItem] = []
    more = False
    client = context.client(instance)
    try:
        for section in (await _sections(client))[:MAX_LIBRARIES]:
            rule = TITLE_RULES.get(str(section.get("type")))
            section_id = _id(section.get("key"))
            if rule is None or section_id is None:
                continue
            query: dict[str, str | int] = {"title": wanted, "X-Plex-Container-Size": limit}
            answer = await get_json(client, rule, path={"section": section_id}, query=query)
            container = _container(answer, instance)
            metadata = _items(container, "Metadata", instance)
            reported = _id(container.get("totalSize"))
            more = more or (reported is not None and reported > len(metadata))
            library = text(KIND, "item.library", section.get("title"), max_length=100)
            found.extend(
                FoundItem(
                    **_item(m).model_copy(update={"library": library}).model_dump(),
                    **ids_from_guids(m.get("Guid")).model_dump(),
                )
                for m in metadata[:limit]
                if _holds(m, folded)
            )
    finally:
        # A deadline may cancel the search; the connection is closed all the same, but not for
        # longer than CLOSE_SECONDS.
        with anyio.move_on_after(CLOSE_SECONDS, shield=True):
            await client.aclose()
    return found[:limit], more or len(found) > limit


# --- plex_recent ---------------------------------------------------------------------------------


class RecentInput(OffsetInput):
    narrows = ("section_id",)
    section_id: int | None = Field(
        default=None, ge=1, le=999_999, description="Only this library (from plex_libraries)"
    )


class Recent(Paged):
    items_field = "items"
    counts_offset_rows = True

    section_id: int | None
    items: list[Item]

    def text(self) -> str:
        lines = [f"{KIND} {self.instance}: {self.returned} of {self.total} recently added"]
        lines.extend(f"{i.added or '?'}: {_item_text(i)} ({i.type or '?'})" for i in self.items)
        return "\n".join(lines)


async def recent(context: ToolContext, arguments: RecentInput) -> Recent:
    instance = choose_instance(context, KIND, arguments.instance)
    query = _window(arguments)
    client = context.client(instance)
    try:
        if arguments.section_id is None:
            answer = await get_json(client, "recent", query=query)
        else:
            path = {"section": arguments.section_id}
            answer = await get_json(client, "section_recent", path=path, query=query)
    finally:
        await client.aclose()
    container = _container(answer, instance)
    metadata = _items(container, "Metadata", instance)
    items = [_item(m) for m in metadata[: arguments.limit]]
    total, more = _total_of(container, metadata[: arguments.limit], arguments, instance)
    return Recent(
        instance=instance,
        section_id=arguments.section_id,
        total=total,
        returned=len(items),
        truncated=more,
        items=items,
    )


# --- plex_item -----------------------------------------------------------------------------------


RatingKey = RatingKeyNumber | Annotated[str, Field(pattern=r"^[1-9][0-9]{0,8}$", max_length=9)]
"""A rating key as a whole number, or as text of digits, which is how Seerr and Tracearr give it:
the value of one app is passed to ``plex_item`` as it is."""


class ItemInput(InstanceInput):
    rating_key: RatingKey = Field(
        description="The item's id (its rating key), as a number or as text of digits, as "
        "Seerr's rating_key and Tracearr's rating_key give it"
    )


class MediaVersion(ToolItem):
    """One version of an item's media, as Plex's database has it; never its file's path."""

    duration_seconds: float | None = Field(description="Its running time, as the container says")
    size_bytes: int | None = Field(description="The size of its files together")
    container: str | None
    bitrate: int | None = Field(
        description=(
            "Its overall bitrate, in kbit/s: Plex does not document the unit, which is measured "
            "(size in bits over running time in milliseconds)"
        )
    )
    video_codec: str | None
    video_resolution: str | None = Field(description="Plex's label: sd, 480, 720, 1080, 4k...")
    width: int | None
    height: int | None
    video_bitrate: int | None = Field(description="The video stream's bitrate, in kbit/s")
    video_frame_rate: float | None = Field(description="The video stream's frames per second")


def _positive(value: object) -> int | None:
    found = _id(value)
    return found if found is not None and found > 0 else None


def _video_stream(parts: list[dict[str, Any]], instance: str) -> dict[str, Any]:
    for part in parts:
        for stream in _items(part, "Stream", instance):
            if _id(stream.get("streamType")) == 1:
                return stream
    return {}


def _media(media: Mapping[str, Any], instance: str) -> MediaVersion:
    parts = _items(media, "Part", instance)
    sizes = [_id(part.get("size")) for part in parts]
    stream = _video_stream(parts, instance)
    duration = _positive(media.get("duration"))
    rate = number(stream.get("frameRate"))
    return MediaVersion(
        duration_seconds=round(duration / 1000, 2) if duration is not None else None,
        size_bytes=sum(s for s in sizes if s is not None) if sizes and None not in sizes else None,
        container=word(media.get("container"), max_length=20),
        bitrate=_positive(media.get("bitrate")),
        video_codec=word(media.get("videoCodec"), max_length=20),
        video_resolution=word(media.get("videoResolution"), max_length=20),
        width=_positive(media.get("width")),
        height=_positive(media.get("height")),
        video_bitrate=_positive(stream.get("bitrate")),
        video_frame_rate=round(rate, 3) if rate is not None and 0 < rate < 1000 else None,
    )


class ItemDetail(ToolOutput):
    instance: str
    item: Item
    guid: str | None = Field(
        description="Plex's GUID for it: plex://, local:// or a legacy agent's"
    )
    match: Match | None = Field(
        description="matched or unmatched, read from the GUID's scheme: a heuristic, since Plex "
        "documents only plex:// (matched); null if the scheme is not one MCParr knows"
    )
    agent: str | None = Field(description="Its library section's agent (an item has none)")
    external_ids: list[str] = Field(description="imdb://, tmdb:// and tvdb:// ids")
    updated: str | None
    media: list[MediaVersion] = Field(
        description="Each version of its media (an episode or film may have several): running "
        "time, size, codec, resolution and bitrates. Plex gives no frame count"
    )

    def text(self) -> str:
        return (
            f"{KIND} {self.instance}: {_item_text(self.item)} ({self.item.type or '?'}, "
            f"{self.match or 'match unknown'}, agent {self.agent or '?'}): "
            f"{self.guid or 'no guid'}; {', '.join(self.external_ids) or 'no external ids'}"
        )


async def item(context: ToolContext, arguments: ItemInput) -> ItemDetail:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)
    try:
        answer = await get_json(client, "item", path={"item": int(arguments.rating_key)})
        metadata = _items(_container(answer, instance), "Metadata", instance)
        if not metadata:
            raise NotFound(f"{KIND} instance {instance!r}: no item with that rating key")
        meta = metadata[0]
        section = _id(meta.get("librarySectionID"))
        agent = None
        if section is not None:
            found = [s for s in await _sections(client) if _id(s.get("key")) == section]
            agent = _agent(found[0].get("agent")) if found else None
    finally:
        await client.aclose()
    guid = _guid(meta.get("guid"))
    external = [
        g["id"]
        for g in _items(meta, "Guid", instance)
        if isinstance(g.get("id"), str) and _EXTERNAL.fullmatch(g["id"])
    ]
    return ItemDetail(
        instance=instance,
        item=_item(meta),
        guid=fixed(guid),
        match=_match(guid),
        agent=agent,
        external_ids=external[:MAX_EXTERNAL_IDS],
        updated=_epoch(meta.get("updatedAt")),
        media=[_media(m, instance) for m in _items(meta, "Media", instance)[:MAX_MEDIA]],
    )


# --- plex_collections and plex_collection -------------------------------------------------------


class CollectionsInput(OffsetInput):
    narrows = ("section_id",)
    section_id: int = Field(ge=1, le=999_999, description="The library (from plex_libraries)")


class Collection(ToolItem):
    rating_key: int | None = Field(description="Plex's id for the collection: plex_collection")
    title: str | None
    subtype: str | None = Field(description="What it holds: movie, show, artist, album...")
    items: int | None = Field(description="How many items it holds")
    smart: bool | None = Field(description="True for a smart collection (filled by a filter)")
    updated: str | None


class Collections(Paged):
    items_field = "collections"
    counts_offset_rows = True

    section_id: int
    collections: list[Collection]

    def text(self) -> str:
        lines = [
            f"{KIND} {self.instance}: {self.returned} of {self.total} collections in library "
            f"{self.section_id}"
        ]
        lines.extend(
            f"{c.rating_key}: {c.title or '?'} ({c.items if c.items is not None else '?'} items"
            f"{', smart' if c.smart else ''})"
            for c in self.collections
        )
        return "\n".join(lines)


def _bit(value: object) -> bool | None:
    """A flag Plex sends as a boolean, 0 or 1, or "0" or "1" (as ``smart``)."""
    if isinstance(value, bool):
        return value
    if value in (0, 1, "0", "1"):
        return value in (1, "1")
    return None


def _collection(meta: Mapping[str, Any]) -> Collection:
    return Collection(
        rating_key=_id(meta.get("ratingKey")),
        title=text(KIND, "collection.title", meta.get("title")),
        subtype=word(meta.get("subtype"), max_length=20),
        items=_id(meta.get("childCount")),
        # Plex leaves ``smart`` out of a regular collection (#132); python-plexapi reads its
        # absence as "0" too (plexapi/collection.py).
        smart=_bit(meta.get("smart", "0")),
        updated=_epoch(meta.get("updatedAt")),
    )


async def collections(context: ToolContext, arguments: CollectionsInput) -> Collections:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)
    try:
        answer = await get_json(
            client,
            "collections",
            path={"section": arguments.section_id},
            query=_window(arguments),
        )
    finally:
        await client.aclose()
    container = _container(answer, instance)
    metadata = _items(container, "Metadata", instance)
    found = [_collection(m) for m in metadata[: arguments.limit]]
    total, more = _total_of(container, metadata[: arguments.limit], arguments, instance)
    return Collections(
        instance=instance,
        section_id=arguments.section_id,
        total=total,
        returned=len(found),
        truncated=more,
        collections=found,
    )


class CollectionInput(OffsetInput):
    rating_key: RatingKey = Field(
        description="The collection's id (from plex_collections), as a number or as text of digits"
    )


class CollectionItems(Paged):
    items_field = "items"
    counts_offset_rows = True

    rating_key: int
    items: list[Item]

    def text(self) -> str:
        lines = [
            f"{KIND} {self.instance}: {self.returned} of {self.total} in collection "
            f"{self.rating_key}"
        ]
        lines.extend(
            f"{i.rating_key}: {_item_text(i)} ({i.type or '?'}, {i.year or '?'})"
            for i in self.items
        )
        return "\n".join(lines)


async def collection(context: ToolContext, arguments: CollectionInput) -> CollectionItems:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)
    try:
        answer = await get_json(
            client,
            "collection_items",
            path={"collection": int(arguments.rating_key)},
            query=_window(arguments),
        )
    finally:
        await client.aclose()
    container = _container(answer, instance)
    metadata = _items(container, "Metadata", instance)
    members = [_item(m) for m in metadata[: arguments.limit]]
    total, more = _total_of(container, metadata[: arguments.limit], arguments, instance)
    return CollectionItems(
        instance=instance,
        rating_key=int(arguments.rating_key),
        total=total,
        returned=len(members),
        truncated=more,
        items=members,
    )


# --- plex_sessions -------------------------------------------------------------------------------


class Session(ToolItem):
    user: str | None = Field(description="The user's display name")
    person: str | None = Field(description=person_code.DESCRIPTION)
    item: Item
    state: str | None = Field(description="playing, paused or buffering")
    progress_percent: float | None
    transcoding: bool = Field(description="True if Plex is transcoding it")
    product: str | None = Field(description="The Plex app playing it")
    platform: str | None
    device: str | None = Field(description="The device's name, hidden unless Masking shows it")
    location: str | None = Field(description="lan or wan")
    bandwidth_kbps: int | None
    live: bool | None = Field(
        description="True for live TV, False if Plex says it is not, None if Plex does not say"
    )


class Sessions(ToolOutput):
    instance: str
    count: int
    live_count: int = Field(
        description="Sessions Plex marks as live TV, of all, not only those shown"
    )
    live_unknown: int = Field(description="Sessions that do not say whether they are live TV")
    sessions: list[Session]
    more_sessions: bool

    def text(self) -> str:
        live = f" ({self.live_count} live)" if self.live_count else ""
        lines = [f"{KIND} {self.instance}: {self.count} sessions{live}"]
        for s in self.sessions:
            progress = "?%" if s.progress_percent is None else f"{s.progress_percent:.0f}%"
            if s.live:
                progress = "live"
            lines.append(
                f"{s.user or '?'}: {_item_text(s.item)} ({s.state or '?'}, {progress}"
                + (", transcoding)" if s.transcoding else ")")
            )
        return "\n".join(lines)


def _progress(meta: Mapping[str, Any]) -> float | None:
    offset, duration = _id(meta.get("viewOffset")), _id(meta.get("duration"))
    if offset is None or not duration or offset > duration:
        return None
    return round(100 * offset / duration, 1)


def _session(meta: Mapping[str, Any]) -> Session:
    player = _one(meta.get("Player"))
    session = _one(meta.get("Session"))
    live = marked(meta.get("live"))
    return Session(
        user=text(KIND, "session.user", _one(meta.get("User")).get("title"), max_length=100),
        person=person_code.code("plex", _one(meta.get("User")).get("id")),
        item=_item(meta),
        state=word(player.get("state"), max_length=20),
        # A live stream has no place in a file: its offset and duration say nothing.
        progress_percent=None if live else _progress(meta),
        transcoding=bool(_one(meta.get("TranscodeSession"))),
        product=text(KIND, "session.product", player.get("product"), max_length=100),
        platform=text(KIND, "session.platform", player.get("platform"), max_length=100),
        device=device_text(KIND, "session.device", player.get("title"), max_length=100),
        location=word(session.get("location"), max_length=10),
        bandwidth_kbps=_id(session.get("bandwidth")),
        live=live,
    )


async def playing_count(client: ServiceClient) -> int:
    """How many sessions Plex lists, in any state. It raises where the answer does not say
    that for certain: ``size`` has to be the number of entries, and only an idle server may
    leave ``Metadata`` out."""
    container = _container(await get_json(client, "sessions"), client.instance)
    size, entries = container.get("size"), container.get("Metadata", [])
    if (
        type(size) is not int
        or not isinstance(entries, list)
        or len(entries) != size
        or not all(isinstance(entry, dict) for entry in entries)
    ):
        raise unexpected(KIND, client.instance)
    return size


async def sessions(context: ToolContext, arguments: InstanceInput) -> Sessions:
    instance = choose_instance(context, KIND, arguments.instance)
    client = context.client(instance)
    try:
        container = _container(await get_json(client, "sessions"), instance)
    finally:
        await client.aclose()
    metadata = _items(container, "Metadata", instance)
    marks = [marked(m.get("live")) for m in metadata]
    declare(ValueKind.DISPLAY_NAME, (_one(m.get("User")).get("title") for m in metadata))
    return Sessions(
        instance=instance,
        count=len(metadata),
        live_count=marks.count(True),
        live_unknown=marks.count(None),
        sessions=[_session(m) for m in metadata[:MAX_SESSIONS]],
        more_sessions=len(metadata) > MAX_SESSIONS,
    )


TOOLS: Final = (
    ToolSpec(
        name="plex_libraries",
        title="Plex libraries",
        description=(
            "Plex's libraries: each one's section id, title, type, agent and scanner, and when it "
            "was last scanned. No folder paths."
        ),
        service=KIND,
        input_model=InstanceInput,
        output_model=Libraries,
        run=libraries,
        requests=("sections",),
    ),
    ToolSpec(
        name="plex_recent",
        title="Plex recently added",
        description=(
            "What Plex added most recently, newest first, from all libraries or one: each item's "
            "rating key (for plex_item), title, show, season and episode, and when it was added."
            " Items added at the same moment have no fixed order, so reading on may repeat or "
            "miss one."
            + " Read as the owner of the token: only what that user may see."
            + " "
            + NO_PLAY_DATA
        ),
        service=KIND,
        input_model=RecentInput,
        output_model=Recent,
        run=recent,
        requests=("recent", "section_recent"),
    ),
    ToolSpec(
        name="plex_item",
        title="Plex item",
        description=(
            "One Plex item by rating key: its title, type, GUID, external ids, its library's "
            "agent, whether it is matched (read from the GUID's scheme, a heuristic), and when it "
            "was added. Read from Plex's database without a refresh; no file paths. An id belongs "
            "to its own server: another Plex server's rating key, or a Jellyfin or Emby id, can be "
            "another title or none. " + NO_PLAY_DATA
        ),
        service=KIND,
        input_model=ItemInput,
        output_model=ItemDetail,
        run=item,
        requests=("item", "sections"),
    ),
    ToolSpec(
        name="plex_sessions",
        title="Plex sessions",
        description=(
            "What Plex is playing now: for each session the user's display name, the item, its "
            "state and progress, whether it is transcoded, the app, lan or wan, and whether it is "
            "live TV (null if Plex does not say), with a count of live sessions. No addresses "
            "or user ids; a device's name is hidden unless Masking shows it. Needs the server "
            "owner's token. For the live TV side, pair it with threadfin_status. "
            + person_code.SENTENCE
            + " The server's owner has none here (Plex calls "
            "the owner 1): the owner's requests in Seerr match Tautulli's and Tracearr's plays by "
            "code, not this tool's sessions."
        ),
        service=KIND,
        input_model=InstanceInput,
        output_model=Sessions,
        run=sessions,
        requests=("sessions",),
    ),
    ToolSpec(
        name="plex_collections",
        title="Plex collections",
        description=(
            "The collections in one Plex library: each one's rating key (for plex_collection), "
            "title, what it holds, how many items, whether it is smart, and when it was updated."
            + " Read as the owner of the token: only what that user may see."
        ),
        service=KIND,
        input_model=CollectionsInput,
        output_model=Collections,
        run=collections,
        requests=("collections",),
    ),
    ToolSpec(
        name="plex_collection",
        title="Plex collection",
        description=(
            "The items in one Plex collection, by its rating key: each one's rating key (for "
            "plex_item), type, title, show, season and episode, and year. No file paths."
            + " Read as the owner of the token: only what that user may see."
        ),
        service=KIND,
        input_model=CollectionInput,
        output_model=CollectionItems,
        run=collection,
        requests=("collection_items",),
    ),
)

PLEX: Final = ServiceKind(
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
    probe_requests=("identity", "sections"),
    headers=headers,
    tools=TOOLS,
)
