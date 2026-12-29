"""The actions on Radarr: monitor one movie, set its quality profile, add or remove its tags, and
create a tag.

Confirmed in Radarr's source (https://github.com/Radarr/Radarr, tag ``v7.1.2.11103``, under
``src/``):

- ``Radarr.Api.V3/Movies/MovieEditorController.cs``, ``SaveAll``: ``PUT /api/v3/movie/editor``
  takes ``movieIds`` with ``monitored``, ``qualityProfileId``, or ``tags`` and ``applyTags``
  (``add`` where it is missing). It sets only what the body holds, answers **200** with the movies,
  and queues a move of files only with ``rootFolderPath`` and ``moveFiles``. An id it has no movie
  for is a 500 before anything is stored. Tag ids are not checked.
- ``NzbDrone.Core/Movies/MovieService.cs``, ``UpdateMovie`` of a list: the auto tagging rules run
  on every save, and can add and remove tags. ``MoviesBulkEditedEvent`` follows, on which
  ``NzbDrone.Core/Download/TrackedDownloads/TrackedDownloadService.cs`` reads each tracked
  download of the movies again from its title alone: a match that came from the grab history can
  lose its movie, and ``CompletedDownloadService.cs`` then holds the import.
- ``NzbDrone.Core/Movies/MovieRepository.cs``: a movie is read joined to its quality profile, so
  one whose profile no longer exists answers 404, and 500 to the editor.
- ``NzbDrone.Core/DecisionEngine/Specifications/RssSync/MonitoredMovieSpecification.cs``: a
  release for a movie that is not monitored is rejected, unless the search was asked for.
- ``NzbDrone.Core/ImportLists/ImportListSyncService.cs``: with list cleaning set to keep and
  unmonitor, a movie on no list is set to unmonitored again.
- ``Radarr.Api.V3/Queue/QueueController.cs``: ``GET /api/v3/queue`` with ``movieIds``.
- ``Radarr.Api.V3/Tags/TagController.cs``: ``POST /api/v3/tag`` takes ``{"label"}`` of ``a-z``,
  ``0-9`` and ``-``, and gives the tag that has the label or makes one.
"""

from __future__ import annotations

from typing import Any, Final, Literal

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
)
from mcparr.writes.wrules import Flag, IdList, WriteRule

KIND: Final = "radarr"
APP: Final = ArrApp(
    kind=KIND,
    app="Radarr",
    noun="movie",
    api="v3",
    ids_key="movieIds",
    id_name="movie_id",
    public_key="tmdbId",
    public_name="tmdb_id",
    public_word="TMDB id",
    title_key="title",
    queue=True,
)

SET_MOVIE: Final = WriteRule(
    name="radarr_edit_movie_monitored",
    method="PUT",
    path="/api/v3/movie/editor",
    body=BodyKind.JSON,
    ids=IdList("movieIds", cap=1),
    free_body={"monitored": Flag()},
)

_MOVIE_ID: Final = "Radarr's id of the movie (radarr_item: id)"
_TMDB_ID: Final = "Its TMDB id (radarr_item: tmdb_id)"


class SetMonitoredInput(ToolInput):
    instance: arr_editor.Instance = None
    movie_id: arr_editor.Id = Field(description=_MOVIE_ID)
    tmdb_id: arr_editor.Id = Field(description=_TMDB_ID)
    monitored: bool = Field(description="true to monitor the movie, false to unmonitor it")
    dry_run: arr_editor.DryRun = False
    confirm_token: arr_editor.ConfirmToken = None


async def plan(context: PlanContext, arguments: SetMonitoredInput) -> Plan:
    instance = arr.instance_of(context, APP, arguments.instance)
    started, app_name = await arr.read_status(context, APP, instance)
    item = await arr.plan_item(context, APP, instance, arguments.movie_id, arguments.tmdb_id)
    wanted = arguments.monitored
    no_change = item.monitored is wanted
    if not no_change:
        await arr.checked_profiles(context, APP, instance, item)
    return Plan(
        target=item.target(APP),
        changes=() if no_change else (Change("monitored", item.monitored, wanted),),
        facts={
            **item.facts(),
            "queued": False if no_change else await arr.queued(context, APP, instance, item),
            "app_started": started,
            "app_name": app_name,
        },
        no_change=no_change,
    )


def _planned(plan: Plan) -> tuple[int, int, bool]:
    movie_id, tmdb_id, change = arr.planned_item(plan, "monitored")
    if type(tmdb_id) is not int or type(change.new) is not bool:
        raise ValueError("this plan's change is not one of monitored")
    return movie_id, tmdb_id, change.new


def expected_request(plan: Plan) -> ExpectedRequest:
    movie_id, _, monitored = _planned(plan)
    return ExpectedRequest(
        rule=SET_MOVIE.name, body={"movieIds": [movie_id], "monitored": monitored}
    )


def meaning(plan: Plan) -> str:
    said = (
        "Radarr's automatic release checks will then include this movie again, and can download it."
        if plan.changes[0].new
        else "Radarr's automatic release checks will then skip this movie; downloads already "
        "started continue."
    )
    return said + arr.queue_warning(plan)


def phrase(plan: Plan) -> str:
    return "Start monitoring" if plan.changes[0].new else "Stop monitoring"


async def apply(context: ApplyContext, plan: Plan) -> ApplyResult:
    movie_id, tmdb_id, monitored = _planned(plan)
    old_tags: Any = plan.facts["tag_ids"]

    async def look(instance: str) -> Seen:
        item, other = await arr.look_at_item(context, APP, instance, movie_id, tmdb_id)
        if other:
            return Seen(other, other)
        also = await arr.other_tags(context, APP, instance, set(old_tags), item.tags)
        return arr.seen(Change("monitored", monitored, item.monitored), also=also)

    return await arr.send_once(context, APP, expected_request(plan), look)


SET_MOVIE_MONITORED: Final = ActionSpec(
    name="radarr_set_monitored",
    title="Monitor or unmonitor a movie",
    description=(
        "Monitors or unmonitors one movie in Radarr. It starts no search. Radarr's checks for "
        "new releases can download a monitored movie and skip an unmonitored one; downloads "
        "already started continue. Auto tagging rules run on the same save and can change tags, "
        "and a queued download of the movie can lose its match. An import list's cleaning can "
        "unmonitor it again."
    ),
    service=KIND,
    cls=ActionClass.LOCAL,
    effects=frozenset(),
    input_model=SetMonitoredInput,
    plan=plan,
    apply=apply,
    expected=expected_request,
    meaning=meaning,
    phrase=phrase,
    plan_reads=("status", "movie", "quality_profiles", "queue", "tags"),
    write_rules=(SET_MOVIE,),
    targets_torrent=False,
    confirmer=Confirmer.PERSON,
    owner_may_delegate=True,
    idempotent=True,
)


class MovieProfileInput(ToolInput):
    instance: arr_editor.Instance = None
    movie_id: arr_editor.Id = Field(description=_MOVIE_ID)
    tmdb_id: arr_editor.Id = Field(description=_TMDB_ID)
    quality_profile: arr_editor.ProfileName = Field(
        max_length=100, description="The quality profile's name, as Radarr shows it"
    )
    dry_run: arr_editor.DryRun = False
    confirm_token: arr_editor.ConfirmToken = None


class MovieTagsInput(ToolInput):
    instance: arr_editor.Instance = None
    movie_id: arr_editor.Id = Field(description=_MOVIE_ID)
    tmdb_id: arr_editor.Id = Field(description=_TMDB_ID)
    change: Literal["add", "remove"] = Field(description="add or remove the tags")
    tags: arr_editor.Labels = Field(description="Labels of tags Radarr has")
    dry_run: arr_editor.DryRun = False
    confirm_token: arr_editor.ConfirmToken = None


SET_MOVIE_PROFILE: Final = arr_editor.quality_profile_action(
    APP,
    MovieProfileInput,
    "Set a movie's quality profile",
    "Sets the quality profile of one movie in Radarr. It starts no search, but Radarr's checks "
    "for new releases, and imports, then use the new profile and can download an upgrade or "
    "another release. Auto tagging rules run on the same save, and a queued download of the "
    "movie can lose its match.",
)

CHANGE_MOVIE_TAGS: Final = arr_editor.change_tags_action(
    APP,
    MovieTagsInput,
    "Add or remove a movie's tags",
    "Adds or removes tags of one movie in Radarr; other tags stay. Tags decide which indexers, "
    "download clients, delay and release profiles and notifications apply, so Radarr can then "
    "download something, or drop a waiting release. Only tags listed in writes.tags.allowed "
    "change. It makes no new tag (radarr_create_tag does). Auto tagging rules run on the same "
    "save, and a queued download can lose its match.",
)

CREATE_RADARR_TAG: Final = arr_editor.create_tag_action(
    APP,
    "Create a Radarr tag",
    "Creates one tag in Radarr, on nothing, if writes.tags.allowed lists it: radarr_change_tags "
    "puts it on a movie. Radarr deletes a tag that stays unused, at its daily cleanup. A label "
    "that exists already changes nothing.",
)
