"""The actions on Lidarr: monitor some albums of one artist, set the artist's quality profile, add
or remove the artist's tags, and create a tag.

Confirmed in Lidarr's source (https://github.com/Lidarr/Lidarr, tag ``v3.1.6.5079``, under
``src/``):

- ``Lidarr.Api.V1/Albums/AlbumController.cs``: ``PUT /api/v1/album/monitor`` takes
  ``{"albumIds": [..], "monitored": bool}`` and answers 202. A missing ``monitored`` is false. For
  an id it has no album for, the others are written and it then answers 500
  (``NzbDrone.Core/Music/Services/AlbumService.cs``, ``SetMonitored``). ``GET /api/v1/album`` with
  ``artistId`` gives an artist's albums; with no filter at all it gives every album.
- ``NzbDrone.Core/DecisionEngine/Specifications/RssSync/MonitoredAlbumSpecification.cs``: a
  release is rejected for an artist, or an album, that is not monitored.
- ``NzbDrone.Core/ImportLists/ImportListSyncService.cs``: an import list can monitor a listed
  album again, and queue a search for it.
- ``Lidarr.Api.V1/Artist/ArtistEditorController.cs``: ``PUT /api/v1/artist/editor`` takes
  ``artistIds`` with ``qualityProfileId``, or ``tags`` and ``applyTags`` (``add`` where it is
  missing), and answers 202. It queues a move of files whenever ``rootFolderPath`` is given.
  ``ArtistEditorValidator.cs`` checks the stored quality profile and metadata profile of every
  artist, and answers 400. ``NzbDrone.Core/Music/Services/ArtistService.cs`` runs no auto
  tagging there; an artist's refresh does, later.
- ``Lidarr.Api.V1/Tags/TagController.cs``: ``POST /api/v1/tag`` takes ``{"label"}``, and gives the
  tag that has the label or makes one.

The search of albums (``lidarr_search_album``), from the same source:

- ``Lidarr.Api.V1/Commands/CommandController.cs``: ``POST /api/v1/command`` with ``name`` and the
  command's own keys answers 201 with the command (``id``, ``name``, ``body``, ``status``,
  ``message``), started as a manual one. ``GET /api/v1/command/{id}`` gives it again.
- ``NzbDrone.Core/IndexerSearch/AlbumSearchCommand.cs`` and ``AlbumSearchService.cs``:
  ``AlbumSearch`` with ``albumIds`` searches for each id in turn, and for each sets the message
  "Album search completed. N reports downloaded.", so of several only the last one's number is
  left. An empty list does nothing and an unknown id fails the command.
- ``NzbDrone.Core/DecisionEngine/Specifications/``: a search that was asked for ignores
  ``monitored``, and ``Search/SingleAlbumSearchMatchSpecification.cs`` rejects other albums and
  discographies.
- ``NzbDrone.Core/Messaging/Commands/CommandQueueManager.cs``, ``Push``: a command with the same
  name and ids that is queued or started is answered as it is, and none is added.
- ``Lidarr.Api.V1/Queue/QueueController.cs``: ``GET /api/v1/queue`` with ``artistIds``.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Annotated, Any, Final, Literal

from pydantic import Field

from mcparr.outbound.rules import BodyKind
from mcparr.tools.registry import ToolInput
from mcparr.writes.actions import arr, arr_editor, arr_search
from mcparr.writes.actions.arr import ArrApp, Seen
from mcparr.writes.classes import ActionClass, Confirmer, Effect, PersonReason
from mcparr.writes.spec import (
    ActionSpec,
    ApplyContext,
    ApplyResult,
    Change,
    ExpectedRequest,
    Plan,
    PlanContext,
    PlanRefused,
)
from mcparr.writes.wrules import Flag, IdList, WriteRule

KIND: Final = "lidarr"
APP: Final = ArrApp(
    kind=KIND,
    app="Lidarr",
    noun="artist",
    api="v1",
    ids_key="artistIds",
    id_name="artist_id",
    public_key="foreignArtistId",
    public_name="foreign_artist_id",
    public_word="MusicBrainz id",
    title_key="artistName",
    auto_tags=False,
    metadata_profile=True,
)

SET_ALBUMS: Final = WriteRule(
    name="lidarr_edit_albums_monitored",
    method="PUT",
    path="/api/v1/album/monitor",
    body=BodyKind.JSON,
    ids=IdList("albumIds", cap=25),
    # Always sent: Lidarr reads a missing one as false.
    free_body={"monitored": Flag()},
)

_ARTIST_ID: Final = "Lidarr's id of the artist (lidarr_item: id)"
_FOREIGN_ID: Final = "The artist's MusicBrainz id (lidarr_item: foreign_artist_id)"
ForeignId = Annotated[
    str,
    Field(
        max_length=36,
        pattern=r"^[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}$",
    ),
]


class SetAlbumsInput(ToolInput):
    instance: arr_editor.Instance = None
    artist_id: arr_editor.Id = Field(description=_ARTIST_ID)
    foreign_artist_id: ForeignId = Field(description=_FOREIGN_ID)
    album_ids: Annotated[list[arr_editor.Id], Field(min_length=1, max_length=25)] = Field(
        description="Lidarr's ids of the albums, as lidarr_item lists them"
    )
    monitored: bool = Field(description="true to monitor them, false to unmonitor them")
    dry_run: arr_editor.DryRun = False
    confirm_token: arr_editor.ConfirmToken = None


def _album(record: Mapping[str, Any]) -> tuple[str, str, bool]:
    """The release date, shown title and ``monitored`` of an album."""
    title, monitored = record.get("title"), record.get("monitored")
    released = record.get("releaseDate")
    if not isinstance(title, str) or not title or type(monitored) is not bool:
        raise arr.unexpected(APP)
    date = released if isinstance(released, str) else ""
    year = date[:4] if len(date) >= 4 and date[:4].isdigit() else ""
    return date, f"{title} ({year})" if year else title, monitored


async def _albums(
    context: PlanContext, instance: str, artist_id: int, wanted: tuple[int, ...]
) -> dict[int, dict[str, Any]]:
    return await arr.read_children(
        context, APP, instance, "albums", "artistId", artist_id, frozenset(wanted)
    )


async def plan(context: PlanContext, arguments: SetAlbumsInput) -> Plan:
    instance = arr.instance_of(context, APP, arguments.instance)
    started, app_name = await arr.read_status(context, APP, instance)
    item = await arr.plan_item(
        context, APP, instance, arguments.artist_id, arguments.foreign_artist_id
    )
    asked = tuple(arguments.album_ids)
    records = await _albums(context, instance, item.id, asked)
    if set(records) != set(asked):
        raise PlanRefused(
            "not_by_artist",
            "At least one of album_ids is not an album of this artist. Look the albums up with "
            "lidarr_item.",
        )
    found = sorted((*_album(record), identity) for identity, record in records.items())
    wanted = arguments.monitored
    differ = [album for album in found if album[2] is not wanted]
    return Plan(
        target=item.target(APP),
        changes=(Change("monitored", not wanted, wanted),) if differ else (),
        items=tuple(album[1] for album in differ),
        facts={
            "item_id": item.id,
            "public_id": item.public,
            "title": item.title,
            "artist_monitored": item.monitored,
            "albums": tuple((album[3], album[2]) for album in found),
            "send": tuple(album[3] for album in differ),
            "app_started": started,
            "app_name": app_name,
        },
        no_change=not differ,
    )


def _planned(plan: Plan) -> tuple[int, str, tuple[int, ...], bool]:
    artist_id, foreign_id, change = arr.planned_item(plan, "monitored")
    send = plan.facts.get("send")
    if (
        not isinstance(foreign_id, str)
        or type(change.new) is not bool
        or not isinstance(send, tuple)
        or not send
    ):
        raise ValueError("this plan names no albums to send")
    return artist_id, foreign_id, send, change.new


def expected_request(plan: Plan) -> ExpectedRequest:
    _, _, send, monitored = _planned(plan)
    return ExpectedRequest(
        rule=SET_ALBUMS.name, body={"albumIds": list(send), "monitored": monitored}
    )


def meaning(plan: Plan) -> str:
    if not plan.changes[0].new:
        return (
            "Lidarr's automatic release checks will then skip these albums; downloads already "
            "started continue. An import list can monitor them again and search for them."
        )
    if plan.facts.get("artist_monitored") is False:
        return (
            "The artist is not monitored, so this has no effect on automatic downloads until the "
            "artist is monitored."
        )
    return "Lidarr's automatic release checks can then download these albums."


def phrase(plan: Plan) -> str:
    start = "Start" if plan.changes[0].new else "Stop"
    return f"{start} monitoring albums of"


async def apply(context: ApplyContext, plan: Plan) -> ApplyResult:
    artist_id, foreign_id, send, monitored = _planned(plan)

    async def look(instance: str) -> Seen:
        _, other = await arr.look_at_item(context, APP, instance, artist_id, foreign_id)
        if other:
            return Seen(other, other)
        records = await _albums(context, instance, artist_id, send)
        held = sum(_album(record)[2] is monitored for record in records.values())
        total = len(send)
        return arr.seen(
            Change("albums_as_asked", f"{total} of {total}", f"{held} of {total}"),
            made=(Change("monitored", monitored, monitored),),
        )

    return await arr.send_once(context, APP, expected_request(plan), look)


SET_ALBUMS_MONITORED: Final = ActionSpec(
    name="lidarr_set_albums_monitored",
    title="Monitor or unmonitor albums",
    description=(
        "Monitors or unmonitors up to 25 albums of one artist in Lidarr. Starts no search. Lidarr "
        "can then download monitored albums of a monitored artist. Running downloads continue; an "
        "import list can monitor an album again and search for it."
    ),
    service=KIND,
    cls=ActionClass.LOCAL,
    effects=frozenset(),
    input_model=SetAlbumsInput,
    plan=plan,
    apply=apply,
    expected=expected_request,
    meaning=meaning,
    phrase=phrase,
    own_words=True,
    plan_reads=("status", "artist", "albums"),
    items_capped=True,
    write_rules=(SET_ALBUMS,),
    targets_torrent=False,
    confirmer=Confirmer.PERSON,
    owner_may_delegate=True,
    idempotent=True,
)


# --- the search -----------------------------------------------------------------------------------

SEARCH: Final = arr_search.command_rule(KIND, "v1", "AlbumSearch", "albumIds")
SEARCHED: Final = arr_search.Kind(
    app=APP,
    singular="album",
    plural="albums",
    joined=", by ",
    rule=SEARCH,
    command="AlbumSearch",
    key="albumIds",
    finished=(re.compile(r"Album search completed\. (?P<count>[0-9]{1,6}) reports downloaded\."),),
)


class AlbumWanted(ToolInput):
    artist_id: arr_editor.Id = Field(description=_ARTIST_ID)
    foreign_artist_id: ForeignId = Field(description=_FOREIGN_ID)
    album_id: arr_editor.Id = Field(description="Lidarr's id of the album, as lidarr_item lists it")


class SearchAlbumsInput(ToolInput):
    instance: arr_editor.Instance = None
    albums: Annotated[list[AlbumWanted], Field(min_length=1, max_length=25)] = Field(
        description="The albums to search for, each with its own artist's two ids"
    )
    dry_run: arr_editor.DryRun = False
    confirm_token: arr_editor.ConfirmToken = None


async def plan_search(context: PlanContext, arguments: SearchAlbumsInput) -> Plan:
    instance = arr.instance_of(context, APP, arguments.instance)
    started, app_name = await arr.read_status(context, APP, instance)
    artists: dict[tuple[int, str], arr.Item] = {}
    records: dict[int, dict[int, dict[str, Any]]] = {}
    for one in arguments.albums:
        pair = (one.artist_id, one.foreign_artist_id.casefold())
        if pair not in artists:
            artists[pair] = await arr.plan_item(context, APP, instance, *pair)
    for artist_id in {one.artist_id for one in arguments.albums}:
        asked = frozenset(a.album_id for a in arguments.albums if a.artist_id == artist_id)
        records[artist_id] = await _albums(context, instance, artist_id, tuple(asked))
        if set(records[artist_id]) != asked:
            raise PlanRefused(
                "not_by_artist",
                "At least one album_id is not an album of the artist named with it. Look the "
                "albums up with lidarr_item.",
            )
    wanted = []
    for one in arguments.albums:
        item = artists[(one.artist_id, one.foreign_artist_id.casefold())]
        record = records[one.artist_id][one.album_id]
        _, name, monitored = _album(record)
        statistics = record.get("statistics")
        files = statistics.get("trackFileCount") if isinstance(statistics, dict) else None
        wanted.append(
            arr_search.Wanted(
                id=one.album_id,
                identity=f"album:{one.album_id}:mbid:{item.public}",
                name=name,
                parent=item.title,
                folder=arr.folder(item.record.get("path")),
                monitored=monitored and item.monitored,
                # One that does not say is taken to have a file.
                has_file=not (type(files) is int and files == 0),
                out=arr_search.released(record.get("releaseDate")),
            )
        )
    queued: set[int] = set()
    queue_read = True
    for artist_id, children in records.items():
        found, whole = await arr_search.queued(
            context, APP, instance, "artistIds", artist_id, "albumId", frozenset(children)
        )
        queued |= found
        queue_read = queue_read and whole
    return arr_search.search_plan(
        SEARCHED,
        wanted,
        in_queue=frozenset(queued),
        queue_read=queue_read,
        started=started,
        app_name=app_name,
    )


def expected_search(plan: Plan) -> ExpectedRequest:
    return arr_search.expected(SEARCHED, plan)


async def apply_search(context: ApplyContext, plan: Plan) -> ApplyResult:
    return await arr_search.send_search(context, SEARCHED, plan)


def meaning_search(plan: Plan) -> str:
    return arr_search.meaning(SEARCHED)


SEARCH_ALBUM: Final = ActionSpec(
    name="lidarr_search_album",
    title="Search for albums",
    description=(
        "Makes Lidarr search your indexers for the albums you name, 25 at most; it can download "
        "what it picks, also in place of files you have. For several, of one artist or more, put "
        "them all in one call. There is no artist or library search."
    ),
    service=KIND,
    cls=ActionClass.INDEXER,
    effects=frozenset({Effect.SEARCH}),
    input_model=SearchAlbumsInput,
    plan=plan_search,
    apply=apply_search,
    expected=expected_search,
    meaning=meaning_search,
    phrase=arr_search.phrase,
    outcome_words=arr_search.outcome_words(),
    own_words=True,
    plan_reads=("status", "artist", "albums", "queue", "command"),
    write_rules=(SEARCH,),
    targets_torrent=False,
    confirmer=Confirmer.PERSON,
    owner_may_delegate=True,
    at_once=True,
    plan_reasons=frozenset({PersonReason.MANY}),
    items_capped=True,
    items_word="albums",
)


class ArtistProfileInput(ToolInput):
    instance: arr_editor.Instance = None
    artist_id: arr_editor.Id = Field(description=_ARTIST_ID)
    foreign_artist_id: ForeignId = Field(description=_FOREIGN_ID)
    quality_profile: arr_editor.ProfileName = Field(
        max_length=100,
        description="The profile's name as Lidarr shows it; a wrong one gets the list",
    )
    dry_run: arr_editor.DryRun = False
    confirm_token: arr_editor.ConfirmToken = None


class ArtistTagsInput(ToolInput):
    instance: arr_editor.Instance = None
    artist_id: arr_editor.Id = Field(description=_ARTIST_ID)
    foreign_artist_id: ForeignId = Field(description=_FOREIGN_ID)
    change: Literal["add", "remove"] = Field(description="add or remove the tags")
    tags: arr_editor.Labels = Field(description="Labels of tags Lidarr has and the owner allows")
    dry_run: arr_editor.DryRun = False
    confirm_token: arr_editor.ConfirmToken = None


SET_ARTIST_PROFILE: Final = arr_editor.quality_profile_action(
    APP,
    ArtistProfileInput,
    "Set an artist's quality profile",
    "Sets one artist's quality profile in Lidarr, by name. Starts no search, but Lidarr's checks "
    "and imports can then download upgrades or other releases.",
)

CHANGE_ARTIST_TAGS: Final = arr_editor.change_tags_action(
    APP,
    ArtistTagsInput,
    "Add or remove an artist's tags",
    "Adds or removes tags the owner allows on one Lidarr artist (lidarr_create_tag makes new "
    "ones). Tags steer downloads, so this can start one or drop a waiting release. A later refresh"
    " can auto-tag.",
)

CREATE_LIDARR_TAG: Final = arr_editor.create_tag_action(
    APP,
    "Create a Lidarr tag",
    "Creates one tag in Lidarr, on nothing, if the owner allows that label; lidarr_change_tags "
    "puts it on an artist. An existing label changes nothing.",
)
