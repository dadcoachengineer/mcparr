"""Maintainerr (PRD sections 4 and 5): its collections, and the items each will act on, and when.

Grounded in Maintainerr ``v3.34.0`` (``apps/server/src``, MIT). Maintainerr has no inbound
authentication: no request carries a credential, and none can be checked.

- ``GET /api/settings/version`` (``settings.controller.ts``) answers the version as plain text,
  from the process's own environment (``settings-data.service.ts``, ``appVersion``): the probe.
  ``GET /api/app/status`` also has the version, but asks GitHub for updates, so it is not used.
- ``GET /api/collections/overlay-data`` (``collections.controller.ts``; since ``v3.4.0``) answers
  every collection with all its items from Maintainerr's database alone
  (``collections.service.ts``, ``getCollectionsForOverlayData``). ``GET /api/collections`` is not
  used: for an item without stored ids it asks the media server and TMDB or TVDB. Neither are the
  paging routes, which ask the media server, nor ``activate`` and ``deactivate``, which are GETs
  that change the media server's collections.

An item's due time is computed the way Maintainerr's collection worker computes it
(``collection-worker.service.ts``): only an active collection whose action is not "do nothing" and
that has a window is handled; a quality-profile change is always due at once; an item is due once
its ``addDate`` plus the window, in fixed days, has passed; an item whose rule evaluation failed is
skipped unless it was added by hand. What the database cannot say is not guessed: the worker also
skips an excluded item, and defers one that is playing, and, on a media server that has a trash
(Plex), one only its rule keeps that is in the trash or whose trash state the media server leaves
unconfirmed (``readTrashState``). A negative window, which Maintainerr's own validation refuses
(``rules.service.ts``, ``validateDeletionWindow``), is reported as unscheduled. The action is the
one stored: Radarr's handler runs "unmonitor and delete existing" on a movie as a delete
(``radarr-action-handler.ts``; ``effectiveArrAction`` in ``packages/contracts``).
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Annotated, Any, Final

from pydantic import Field

from mcparr.config import KindSchema
from mcparr.kinds.base import Probe, ServiceKind
from mcparr.kinds.common import (
    MAX_LIMIT,
    SCHEDULED_NOT_UNWATCHED,
    Paged,
    app_version,
    as_dict,
    as_list,
    choose_instance,
    flag,
    read,
    text,
    when,
    whole,
    word,
)
from mcparr.kinds.servarr import NoOptions, OffsetInput, shown_range
from mcparr.masking_policy import ValueKind
from mcparr.outbound.client import ServiceClient
from mcparr.outbound.rules import RequestList, RequestRule
from mcparr.tools.registry import ToolContext, ToolOutput, ToolSpec

KIND: Final = "maintainerr"

SCHEMA: Final = KindSchema(
    name=KIND, credential_parts=frozenset(), required_parts=frozenset(), options=NoOptions
)

REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        RequestRule("version", "GET", "/api/settings/version"),
        RequestRule("collections", "GET", "/api/collections/overlay-data"),
    ),
)

MAX_COLLECTIONS: Final = 200

# ``ServarrAction`` (``packages/contracts/src/collections/servarr-action.ts``), by its value.
_ACTIONS: Final = (
    "delete",
    "unmonitor_delete_all",
    "unmonitor_delete_existing",
    "unmonitor",
    "do_nothing",
    "delete_show_if_empty",
    "unmonitor_show_if_empty",
    "change_quality_profile",
)
_DO_NOTHING: Final = 4
_CHANGE_QUALITY_PROFILE: Final = 7
_TYPES: Final = frozenset({"movie", "show", "season", "episode"})


async def probe(client: ServiceClient) -> Probe:
    response = await client.send("version")
    try:
        found = response.content.decode("ascii").strip()
    except UnicodeDecodeError:
        found = None
    version = app_version(found, KIND, client.instance)
    return Probe(version=None if version == "0.0.0" else version)


def _action(value: object) -> str | None:
    found = whole(value)
    return _ACTIONS[found] if found is not None and 0 <= found < len(_ACTIONS) else None


def _window(collection: dict[str, Any]) -> int | None:
    """The days after which the worker acts on an item, or None if it never does."""
    if collection.get("isActive") is not True:
        return None
    action = whole(collection.get("arrAction"))
    if action is None or not 0 <= action < len(_ACTIONS) or action == _DO_NOTHING:
        return None
    if action == _CHANGE_QUALITY_PROFILE:
        return 0
    days = whole(collection.get("deleteAfterDays"))
    return days if days is not None and 0 <= days <= 36500 else None


def _id(value: object) -> int | None:
    found = whole(value)
    return found if found is not None and 0 < found < 2**53 else None


async def _collections(context: ToolContext, instance: str) -> list[dict[str, Any]]:
    answer = as_list(await read(context, instance, "collections"), KIND, instance)
    return [as_dict(c, KIND, instance) for c in answer]


class Collection(ToolOutput):
    collection_id: int | None
    title: str | None
    type: str | None = Field(description="movie, show, season or episode")
    library_id: str | None = Field(description="The media server's library the collection is in")
    active: bool | None
    action: str | None = Field(
        description="What Maintainerr does to an item when it is due, such as delete or unmonitor"
    )
    delete_after_days: int | None = Field(
        description="Days an item stays in the collection before the action, as stored"
    )
    scheduled: bool = Field(
        description="Whether Maintainerr's worker acts on this collection's items at all: it is "
        "active, its action is not do_nothing, and it has a window"
    )
    items: int
    created: str | None


class CollectionsInput(OffsetInput):
    limit: Annotated[
        int,
        Field(ge=1, le=MAX_LIMIT, description=f"Most collections to return (1 to {MAX_LIMIT})"),
    ] = MAX_COLLECTIONS


class Collections(Paged):
    counts_offset_rows = True
    items_field = "collections"

    collections: list[Collection]
    more_collections: bool = Field(description="True if more collections follow these")
    offset: int = Field(default=0, exclude_if=lambda value: value == 0)

    def text(self) -> str:
        lines = [
            f"{KIND} {self.instance}: {self.total} collections"
            f"{shown_range(self.returned, self.offset)}"
        ]
        for c in self.collections:
            if not c.scheduled:
                state = "not scheduled"
            elif c.action == "change_quality_profile":
                state = f"{c.action} at once"  # the worker does not wait for the window (#59)
            else:
                state = f"{c.action} after {c.delete_after_days} days"
            lines.append(f"{c.title} ({c.type}): {c.items} items, {state}")
        return "\n".join(lines)


async def collections(context: ToolContext, arguments: CollectionsInput) -> Collections:
    instance = choose_instance(context, KIND, arguments.instance)
    found = await _collections(context, instance)
    # One request answers every collection and cannot start later: the page is cut from it here.
    page = [_collection(c) for c in found[arguments.offset : arguments.offset + arguments.limit]]
    more = arguments.offset + len(page) < len(found)
    return Collections(
        instance=instance,
        total=len(found),
        returned=len(page),
        truncated=more,
        offset=arguments.offset,
        collections=page,
        more_collections=more,
    )


def _collection(collection: dict[str, Any]) -> Collection:
    kind = collection.get("type")
    media = collection.get("media")
    return Collection(
        collection_id=_id(collection.get("id")),
        title=text(KIND, "collection.title", collection.get("title"), max_length=200),
        type=kind if isinstance(kind, str) and kind in _TYPES else None,
        library_id=word(collection.get("libraryId"), max_length=64, identifier=True),
        active=flag(collection.get("isActive")),
        action=_action(collection.get("arrAction")),
        delete_after_days=whole(collection.get("deleteAfterDays")),
        scheduled=_window(collection) is not None,
        items=len(media) if isinstance(media, list) else 0,
        created=when(collection.get("addDate")),
    )


class PendingInput(OffsetInput):
    collection_id: int | None = Field(
        default=None, ge=1, le=2**31 - 1, description="Only this collection's items"
    )


class PendingItem(ToolOutput):
    collection_id: int | None
    collection: str | None
    action: str | None
    type: str | None
    tmdb_id: int | None
    tvdb_id: int | None
    media_server_id: str | None = Field(
        description="The item's id on the media server: for Plex, its rating key (see plex_item)"
    )
    added: str | None = Field(description="When the item joined the collection (to the day)")
    due: str | None = Field(
        description="When Maintainerr's worker acts on it: added plus the collection's window. "
        "The worker runs on a schedule, so it acts at its first run after this"
    )


class Pending(Paged):
    counts_offset_rows = True
    items_field = "items"

    collection_id: int | None
    items: list[PendingItem]
    offset: int = Field(default=0, exclude_if=lambda value: value == 0)
    skipped_items: int = Field(
        description="Items in scheduled collections that the worker skips because their rule "
        "evaluation failed"
    )
    unscheduled_collections: int = Field(
        description="Collections the worker does not act on: inactive, do_nothing, or no window"
    )

    def text(self) -> str:
        lines = [
            f"{KIND} {self.instance}: {self.returned} of {self.total} items scheduled"
            f"{shown_range(self.returned, self.offset)}"
        ]
        lines += [
            f"{i.due or '?'}: {i.action} {i.type} tmdb {i.tmdb_id} tvdb {i.tvdb_id} "
            f"in {i.collection}"
            for i in self.items
        ]
        return "\n".join(lines)


async def pending(context: ToolContext, arguments: PendingInput) -> Pending:
    instance = choose_instance(context, KIND, arguments.instance)
    found = await _collections(context, instance)
    if arguments.collection_id is not None:
        found = [c for c in found if _id(c.get("id")) == arguments.collection_id]
    items: list[tuple[datetime | None, PendingItem]] = []
    skipped = unscheduled = 0
    for collection in found:
        window = _window(collection)
        if window is None:
            unscheduled += 1
            continue
        for media in as_list(collection.get("media", []), KIND, instance):
            item = as_dict(media, KIND, instance)
            if item.get("ruleEvaluationFailed") is True and not _manual(item):
                skipped += 1
                continue
            items.append(_pending(collection, item, window))
    items.sort(key=lambda pair: (pair[0] is None, pair[0] or datetime.min))
    shown = [item for _, item in items[arguments.offset : arguments.offset + arguments.limit]]
    return Pending(
        instance=instance,
        total=len(items),
        returned=len(shown),
        truncated=arguments.offset + len(shown) < len(items),
        offset=arguments.offset,
        collection_id=arguments.collection_id,
        items=shown,
        skipped_items=skipped,
        unscheduled_collections=unscheduled,
    )


def _manual(item: dict[str, Any]) -> bool:
    """``hasCollectionMediaManualMembership`` (``collection_media.entities.ts``)."""
    return item.get("isManual") is True or item.get("manualMembershipSource") is not None


def _pending(
    collection: dict[str, Any], item: dict[str, Any], window: int
) -> tuple[datetime | None, PendingItem]:
    added = when(item.get("addDate"))
    due: datetime | None = None
    if added is not None:
        try:
            due = datetime.fromisoformat(added) + timedelta(days=window)
        except OverflowError:  # past the year 9999: Maintainerr cannot write such a date (#59)
            due = None
    kind = collection.get("type")
    return due, PendingItem(
        collection_id=_id(collection.get("id")),
        collection=text(KIND, "collection.title", collection.get("title"), max_length=200),
        action=_action(collection.get("arrAction")),
        type=kind if isinstance(kind, str) and kind in _TYPES else None,
        tmdb_id=_id(item.get("tmdbId")),
        tvdb_id=_id(item.get("tvdbId")),
        media_server_id=word(item.get("mediaServerId"), max_length=64, identifier=True),
        added=added,
        due=due.isoformat().replace("+00:00", "Z") if due is not None else None,
    )


TOOLS: Final = (
    ToolSpec(
        name="maintainerr_collections",
        title="Maintainerr collections",
        description="Maintainerr's collections: each one's type, library, action, window and item "
        "count, and whether its worker acts on it. Read from Maintainerr's database alone. "
        + SCHEDULED_NOT_UNWATCHED,
        service=KIND,
        input_model=CollectionsInput,
        output_model=Collections,
        run=collections,
        requests=("collections",),
    ),
    ToolSpec(
        name="maintainerr_pending",
        title="Maintainerr pending actions",
        description="The items Maintainerr's worker will act on (delete, unmonitor or change "
        "quality profile), soonest first, with when each is due, computed as Maintainerr does. "
        "Maintainerr stores no titles: an item is named by its TMDB, TVDB and media server ids. "
        "Times are to the day. The worker also skips an excluded item and defers one that is "
        "playing or, on Plex, in the trash, which its database does not show. On a Radarr "
        "collection, unmonitor_delete_existing deletes the movie. " + SCHEDULED_NOT_UNWATCHED,
        service=KIND,
        input_model=PendingInput,
        output_model=Pending,
        run=pending,
        requests=("collections",),
    ),
)

MAINTAINERR: Final = ServiceKind(
    values=frozenset({ValueKind.ADDRESS, ValueKind.EMAIL, ValueKind.USER_NAME}),
    schema=SCHEMA,
    request_list=REQUESTS,
    probe=probe,
    probe_requests=("version",),
    tools=TOOLS,
)
