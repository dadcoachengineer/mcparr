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
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Annotated, Any, Final, Literal

from pydantic import Field

from mcparr.outbound.rules import BodyKind
from mcparr.tools.registry import ToolInput
from mcparr.writes.actions import arr, arr_editor
from mcparr.writes.actions.arr import ArrApp, Seen
from mcparr.writes.classes import ActionClass, Confirmer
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
        return arr.seen(Change("albums_as_asked", f"{total} of {total}", f"{held} of {total}"))

    return await arr.send_once(context, APP, expected_request(plan), look)


SET_ALBUMS_MONITORED: Final = ActionSpec(
    name="lidarr_set_albums_monitored",
    title="Monitor or unmonitor albums",
    description=(
        "Monitors or unmonitors up to 25 albums of one artist in Lidarr. It starts no search and "
        "does not change the artist. Lidarr's checks for new releases can download a monitored "
        "album of a monitored artist, and skip an unmonitored one. Unmonitoring stops no running "
        "download, and an import list can monitor an album again and search for it."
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
    plan_reads=("status", "artist", "albums"),
    write_rules=(SET_ALBUMS,),
    targets_torrent=False,
    confirmer=Confirmer.PERSON,
    owner_may_delegate=True,
    idempotent=True,
)


class ArtistProfileInput(ToolInput):
    instance: arr_editor.Instance = None
    artist_id: arr_editor.Id = Field(description=_ARTIST_ID)
    foreign_artist_id: ForeignId = Field(description=_FOREIGN_ID)
    quality_profile: arr_editor.ProfileName = Field(
        max_length=100, description="The quality profile's name, as Lidarr shows it"
    )
    dry_run: arr_editor.DryRun = False
    confirm_token: arr_editor.ConfirmToken = None


class ArtistTagsInput(ToolInput):
    instance: arr_editor.Instance = None
    artist_id: arr_editor.Id = Field(description=_ARTIST_ID)
    foreign_artist_id: ForeignId = Field(description=_FOREIGN_ID)
    change: Literal["add", "remove"] = Field(description="add or remove the tags")
    tags: arr_editor.Labels = Field(description="Labels of tags Lidarr has")
    dry_run: arr_editor.DryRun = False
    confirm_token: arr_editor.ConfirmToken = None


SET_ARTIST_PROFILE: Final = arr_editor.quality_profile_action(
    APP,
    ArtistProfileInput,
    "Set an artist's quality profile",
    "Sets the quality profile of one artist in Lidarr. It starts no search, but Lidarr's checks "
    "for new releases, and imports, then use the new profile and can download upgrades or other "
    "releases.",
)

CHANGE_ARTIST_TAGS: Final = arr_editor.change_tags_action(
    APP,
    ArtistTagsInput,
    "Add or remove an artist's tags",
    "Adds or removes tags of one artist in Lidarr; other tags stay. Tags decide which indexers, "
    "download clients, delay and release profiles and notifications apply, so Lidarr can then "
    "download something, or drop a waiting release. Only tags listed in writes.tags.allowed "
    "change. It makes no new tag (lidarr_create_tag does). Lidarr's auto tagging rules can change"
    " tags at a later refresh.",
)

CREATE_LIDARR_TAG: Final = arr_editor.create_tag_action(
    APP,
    "Create a Lidarr tag",
    "Creates one tag in Lidarr, on nothing, if writes.tags.allowed lists it: lidarr_change_tags "
    "puts it on an artist. Lidarr deletes a tag that stays unused, at its daily cleanup. A label "
    "that exists already changes nothing.",
)
