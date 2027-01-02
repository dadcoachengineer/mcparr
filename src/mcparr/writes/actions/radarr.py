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

The search of movies (``radarr_search_movie``), from the same source:

- ``Radarr.Api.V3/Commands/CommandController.cs``: ``POST /api/v3/command`` with ``name`` and the
  command's own keys answers 201 with the command (``id``, ``name``, ``body``, ``status``,
  ``message``), started as a manual one. ``GET /api/v3/command/{id}`` gives it again.
- ``NzbDrone.Core/IndexerSearch/MoviesSearchCommand.cs`` and ``MoviesSearchService.cs``:
  ``MoviesSearch`` with ``movieIds``. Its message at the end is "Completed search for M movies.
  N reports downloaded.", a total (``v5.2.6.8376``: "Movie search completed. N reports
  downloaded."). A search that failed for one movie is logged and the others go on. An empty list
  searches nothing and an unknown id fails the command.
- ``NzbDrone.Core/DecisionEngine/Specifications/``: a search that was asked for ignores
  ``monitored`` (``MonitoredMovieSpecification.cs``), availability
  (``AvailabilitySpecification.cs``) and the delay profile (``DelaySpecification.cs``).
- ``NzbDrone.Core/Messaging/Commands/CommandQueueManager.cs``, ``Push``: a command with the same
  name and ids that is queued or started is answered as it is, and none is added.
- ``NzbDrone.Core/MediaFiles/UpgradeMediaFileService.cs`` and ``RecycleBinProvider.cs``: a better
  release takes the file's place, and the old file is deleted where no recycle bin is set.
"""

from __future__ import annotations

import re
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
    any_label=False,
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
    auto = " Its auto tagging rules run on the same save and can change tags."
    return said + auto + arr.queue_warning(plan)


def phrase(plan: Plan) -> str:
    return "Start monitoring" if plan.changes[0].new else "Stop monitoring"


async def apply(context: ApplyContext, plan: Plan) -> ApplyResult:
    movie_id, tmdb_id, monitored = _planned(plan)
    old_tags: Any = plan.facts["tag_ids"]

    async def look(instance: str) -> Seen:
        item, other = await arr.look_at_item(context, APP, instance, movie_id, tmdb_id)
        if other:
            return Seen(other, other)
        others = arr.other_tags(set(old_tags), item.tags)
        return arr.seen(Change("monitored", monitored, item.monitored), others=others)

    return await arr.send_once(context, APP, expected_request(plan), look)


SET_MOVIE_MONITORED: Final = ActionSpec(
    name="radarr_set_monitored",
    title="Monitor or unmonitor a movie",
    description=(
        "Monitors or unmonitors one movie in Radarr. Starts no search, but Radarr can then "
        "download a monitored movie; running downloads continue. Saving can change tags (auto "
        "tagging) and unmatch a queued download."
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
    own_words=True,
    plan_reads=("status", "movie", "quality_profiles", "queue"),
    write_rules=(SET_MOVIE,),
    targets_torrent=False,
    confirmer=Confirmer.PERSON,
    owner_may_delegate=True,
    idempotent=True,
)


# --- the search -----------------------------------------------------------------------------------

SEARCH: Final = arr_search.command_rule(KIND, "v3", "MoviesSearch", "movieIds")
SEARCHED: Final = arr_search.Kind(
    app=APP,
    singular="movie",
    plural="movies",
    joined="",
    rule=SEARCH,
    command="MoviesSearch",
    key="movieIds",
    finished=(
        re.compile(
            r"Completed search for (?P<items>[0-9]{1,6}) movies\. "
            r"(?P<count>[0-9]{1,6}) reports downloaded\."
        ),
        re.compile(r"Movie search completed\. (?P<count>[0-9]{1,6}) reports downloaded\."),
    ),
    not_out="not out on digital or disc yet",
    date_words="digital or disc release date",
)


class MovieWanted(ToolInput):
    movie_id: arr_editor.Id = Field(description=_MOVIE_ID)
    tmdb_id: arr_editor.Id = Field(description=_TMDB_ID)


class SearchMoviesInput(ToolInput):
    instance: arr_editor.Instance = None
    movies: Annotated[list[MovieWanted], Field(min_length=1, max_length=25)] = Field(
        description="The movies to search for, each with its two ids"
    )
    dry_run: arr_editor.DryRun = False
    confirm_token: arr_editor.ConfirmToken = None


async def plan_search(context: PlanContext, arguments: SearchMoviesInput) -> Plan:
    instance = arr.instance_of(context, APP, arguments.instance)
    started, app_name = await arr.read_status(context, APP, instance)
    wanted = []
    for one in arguments.movies:
        item = await arr.plan_item(context, APP, instance, one.movie_id, one.tmdb_id)
        record = item.record
        # Not isAvailable, which follows the movie's minimum availability.
        home = [
            arr_search.released(record.get(key)) for key in ("digitalRelease", "physicalRelease")
        ]
        has_file = record.get("hasFile")
        wanted.append(
            arr_search.Wanted(
                id=item.id,
                identity=f"movie:{item.id}:tmdb:{item.public}",
                name=item.title,
                folder=arr.folder(record.get("path")),
                monitored=item.monitored,
                has_file=has_file if type(has_file) is bool else None,
                cutoff=arr_search.cutoff_of(record.get("movieFile")),
                out=True if True in home else False if False in home else None,
            )
        )
    queued: set[int] = set()
    queue_read = True
    for movie in wanted:
        found, whole = await arr_search.queued(
            context, APP, instance, "movieIds", movie.id, "movieId", frozenset({movie.id})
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


SEARCH_MOVIE: Final = ActionSpec(
    name="radarr_search_movie",
    title="Search for movies",
    description=(
        "Makes Radarr search your indexers for the movies you name, 25 at most; it can download "
        "what it picks, also in place of a file you have, and also for a movie that is not "
        "monitored or not out. For several, put them all in one call. There is no library search."
    ),
    service=KIND,
    cls=ActionClass.INDEXER,
    effects=frozenset({Effect.SEARCH}),
    input_model=SearchMoviesInput,
    plan=plan_search,
    apply=apply_search,
    expected=expected_search,
    meaning=meaning_search,
    phrase=arr_search.phrase,
    outcome_words=arr_search.outcome_words(),
    own_words=True,
    plan_reads=("status", "movie", "queue", "command"),
    write_rules=(SEARCH,),
    targets_torrent=False,
    confirmer=Confirmer.PERSON,
    owner_may_delegate=True,
    at_once=True,
    plan_reasons=frozenset({PersonReason.MANY}),
    items_capped=True,
    items_word="movies",
)


class MovieProfileInput(ToolInput):
    instance: arr_editor.Instance = None
    movie_id: arr_editor.Id = Field(description=_MOVIE_ID)
    tmdb_id: arr_editor.Id = Field(description=_TMDB_ID)
    quality_profile: arr_editor.ProfileName = Field(
        max_length=100,
        description="The profile's name as Radarr shows it; a wrong one gets the list",
    )
    dry_run: arr_editor.DryRun = False
    confirm_token: arr_editor.ConfirmToken = None


class MovieTagsInput(ToolInput):
    instance: arr_editor.Instance = None
    movie_id: arr_editor.Id = Field(description=_MOVIE_ID)
    tmdb_id: arr_editor.Id = Field(description=_TMDB_ID)
    change: Literal["add", "remove"] = Field(description="add or remove the tags")
    tags: arr_editor.Labels = Field(description="Labels of tags Radarr has and the owner allows")
    dry_run: arr_editor.DryRun = False
    confirm_token: arr_editor.ConfirmToken = None


SET_MOVIE_PROFILE: Final = arr_editor.quality_profile_action(
    APP,
    MovieProfileInput,
    "Set a movie's quality profile",
    "Sets one movie's quality profile in Radarr, by name. Starts no search, but Radarr can then "
    "download an upgrade or another release. Saving can change tags and unmatch a queued download.",
)

CHANGE_MOVIE_TAGS: Final = arr_editor.change_tags_action(
    APP,
    MovieTagsInput,
    "Add or remove a movie's tags",
    "Adds or removes tags the owner allows on one Radarr movie (radarr_create_tag makes new ones)."
    " Tags steer downloads, so this can start one or drop a waiting release. Saving can change "
    "other tags and unmatch a queued download.",
)

CREATE_RADARR_TAG: Final = arr_editor.create_tag_action(
    APP,
    "Create a Radarr tag",
    "Creates one tag in Radarr, on nothing, if the owner allows that label; radarr_change_tags "
    "puts it on a movie. An existing label changes nothing.",
)
