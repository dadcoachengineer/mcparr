"""The actions on Sonarr: monitor one series or some of its episodes, set a series' quality
profile, add or remove its tags, and create a tag.

``sonarr_set_monitored`` is ``PUT /api/v3/series/editor`` with
``{"seriesIds": [id], "monitored": bool}`` and nothing else. Confirmed in Sonarr's source
(https://github.com/Sonarr/Sonarr, tag ``v4.0.20.3014``, under ``src/``):

- ``Sonarr.Api.V3/Series/SeriesEditorController.cs``, ``SaveAll``: it loads the stored series of
  ``seriesIds`` and sets on each only the fields the body holds. A move of files is queued only
  with ``rootFolderPath`` and ``moveFiles``. It answers 202 with a list of series.
- ``NzbDrone.Core/Datastore/BasicRepository.cs``, ``Get``: an id with no series is an error
  before anything is stored, which ``Sonarr.Http/ErrorManagement/SonarrErrorPipeline.cs``
  answers with 500.
- ``NzbDrone.Core/Tv/SeriesService.cs``, ``UpdateSeries`` of a list: it does not compare
  seasons, so no season or episode flag changes. A path is rebuilt only for a series with a
  ``rootFolderPath``, which a stored series has none of
  (``NzbDrone.Core/Datastore/TableMapping.cs``). The auto tagging rules run on every save, and
  can add and remove tags.
- ``SeriesBulkEditedEvent``, which it publishes, is handled by
  ``Sonarr.Api.V3/Series/SeriesController.cs`` alone, which tells Sonarr's own interface. No
  search, refresh, move or deletion follows from it.
- ``NzbDrone.Core/DecisionEngine/Specifications/RssSync/MonitoredEpisodeSpecification.cs``: a
  release for a series that is not monitored is rejected, unless it comes from a search that does
  not ask for monitored episodes only. The RSS check is no search, so it rejects it.
- ``NzbDrone.Core/Download/RedownloadFailedDownloadService.cs``: a failed download can start a
  new search (``AutoRedownloadFailed``, on by default). For one or two episodes that is an
  ``EpisodeSearchCommand``, and ``NzbDrone.Core/IndexerSearch/ReleaseSearchService.cs``,
  ``EpisodeSearch``, does not ask for monitored episodes only. Nothing on the way to a change of
  ``monitored`` removes what is queued.
- ``NzbDrone.Core/Tv/EpisodeRefreshedService.cs``: for a monitored series, monitored episodes
  that a refresh adds and that aired in the last 14 days (or air within a day) are searched
  after the next series scan (``NzbDrone.Core/Tv/SeriesScannedHandler.cs``).
- ``Sonarr.Api.V3/Series/SeriesController.cs``: ``GET /api/v3/series/{id}`` reads stored rows,
  and answers 404 for an id it has no series for.
- ``Sonarr.Api.V3/System/SystemController.cs``: ``GET /api/v3/system/status`` holds ``appName``,
  ``instanceName`` and ``startTime``.

The changes of episodes and of new tags, from the same source:

- ``Sonarr.Api.V3/Episodes/EpisodeController.cs``: ``PUT /api/v3/episode/monitor`` takes
  ``episodeIds`` and ``monitored``; a body without ``monitored`` unmonitors them.
  ``GET /api/v3/episode`` with ``seriesId`` reads the series' episodes.
- ``Sonarr.Api.V3/Tags/TagController.cs``: ``POST /api/v3/tag`` takes ``{"label"}``, which Sonarr
  does not validate, and answers 201 with the id and the label.

The search of episodes (``sonarr_search_episode``), from the same source:

- ``Sonarr.Api.V3/Commands/CommandController.cs``: ``POST /api/v3/command`` with ``name`` and the
  command's own keys answers 201 with the command (``id``, ``name``, ``body``, ``status``,
  ``message``), started as a manual one. ``GET /api/v3/command/{id}`` gives it again.
- ``NzbDrone.Core/IndexerSearch/EpisodeSearchCommand.cs`` and ``EpisodeSearchService.cs``:
  ``EpisodeSearch`` with ``episodeIds`` searches for each id in turn, and for each sets the
  message "Episode search completed. N reports downloaded.", so of several only the last one's
  number is left. An empty list does nothing and an unknown id fails the command.
- ``NzbDrone.Core/IndexerSearch/ReleaseSearchService.cs``: an episode of season 0 is searched as
  a special, which ``DecisionEngine/Specifications/Search/`` holds to no one episode, so a season
  pack passes. MCParr searches for none. For others, a release of several episodes that holds the
  asked one passes. A search asks for no monitored episodes only, and errors of an indexer are
  logged and not reported.
- ``NzbDrone.Core/Messaging/Commands/CommandQueueManager.cs``, ``Push``: a command with the same
  name and ids that is queued or started is answered as it is, and none is added.

A full ``PUT /api/v3/series/{id}`` is not used: it stores the whole object the body holds, and
its seasons without their images (``Sonarr.Api.V3/Series/SeasonResource.cs``, ``ToModel``).

The body names the series by Sonarr's id alone. The plan compares ``tvdbId`` just before the
send, and the read back compares it again: an id that a restored database gives to another series
between the second plan and the send is found by the read back (``tvdbId``), not before.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Annotated, Any, Final, Literal

from pydantic import Field

from mcparr.kinds.common import InstanceName
from mcparr.outbound.client import ServiceError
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
    Outcome,
    Plan,
    PlanContext,
    PlanRefused,
    Target,
)
from mcparr.writes.wclient import WriteUnknown
from mcparr.writes.wrules import Flag, IdList, WriteRule

KIND: Final = "sonarr"
APP: Final = ArrApp(
    kind=KIND,
    app="Sonarr",
    noun="series",
    api="v3",
    ids_key="seriesIds",
    id_name="series_id",
    public_key="tvdbId",
    public_name="tvdb_id",
    public_word="TheTVDB id",
    title_key="title",
)

SET_SERIES: Final = WriteRule(
    name="sonarr_edit_series_monitored",
    method="PUT",
    path="/api/v3/series/editor",
    body=BodyKind.JSON,
    ids=IdList("seriesIds", cap=1),
    free_body={"monitored": Flag()},
)

_MAX_ID: Final = 2_147_483_647


class SetMonitoredInput(ToolInput):
    instance: InstanceName | None = Field(
        default=None,
        description="The Sonarr instance to change; may be left out when there is one",
    )
    series_id: Annotated[int, Field(ge=1, le=_MAX_ID)] = Field(
        description="Sonarr's own id of the series, as sonarr_item gives it (id)"
    )
    tvdb_id: Annotated[int, Field(ge=1, le=_MAX_ID)] = Field(
        description="The TheTVDB id of the same series, as sonarr_item gives it (tvdb_id). The "
        "change is refused if the series with series_id has another one"
    )
    monitored: bool = Field(description="true to monitor the series, false to unmonitor it")
    dry_run: bool = Field(default=False, description="true to preview alone, without a code")
    confirm_token: Annotated[
        str | None,
        Field(
            pattern=r"^[A-Za-z0-9_-]{1,128}$",
            max_length=128,
            description="The code from the preview of this same change. Leave it out to preview",
        ),
    ] = None


async def _read_series(context: PlanContext, instance: str, series_id: int) -> dict[str, Any]:
    return await arr.read_object(context, APP, instance, "series", path={"id": series_id})


def _checked(series: dict[str, Any]) -> tuple[int, int, bool]:
    """The id, the TheTVDB id and ``monitored`` of a series."""
    series_id, tvdb_id, monitored = series.get("id"), series.get("tvdbId"), series.get("monitored")
    if type(series_id) is not int or type(tvdb_id) is not int or type(monitored) is not bool:
        raise arr.unexpected(APP)
    return series_id, tvdb_id, monitored


async def plan(context: PlanContext, arguments: SetMonitoredInput) -> Plan:
    instance = arr.instance_of(context, APP, arguments.instance)
    started, app_name = await arr.read_status(context, APP, instance)
    try:
        series = await _read_series(context, instance, arguments.series_id)
    except ServiceError as error:
        if error.status != 404:
            raise
        raise PlanRefused("not_found", "Sonarr has no series with this series_id.") from None
    series_id, tvdb_id, monitored = _checked(series)
    title, year = series.get("title"), series.get("year")
    if not isinstance(title, str) or not title or type(year) is not int:
        raise arr.unexpected(APP)
    if series_id != arguments.series_id:
        raise arr.unexpected(APP)
    if tvdb_id != arguments.tvdb_id:
        raise PlanRefused(
            "target_mismatch",
            "The series with this series_id has another TheTVDB id than tvdb_id. Look the series "
            "up again.",
        )
    wanted = arguments.monitored
    no_change = monitored is wanted
    return Plan(
        target=Target(
            identity=f"series:{series_id}:tvdb:{tvdb_id}",
            title=arr.display_title(title, year),
            path_tail=arr.folder(series.get("path")),
        ),
        changes=() if no_change else (Change("monitored", monitored, wanted),),
        facts={
            "series_id": series_id,
            "tvdb_id": tvdb_id,
            "title": title,
            "year": year,
            "monitored": monitored,
            "app_started": started,
            "app_name": app_name,
        },
        no_change=no_change,
    )


def _planned(plan: Plan) -> tuple[int, int, bool]:
    """The series id, the TheTVDB id and the new value of ``monitored`` that a plan holds."""
    series_id, tvdb_id = plan.facts.get("series_id"), plan.facts.get("tvdb_id")
    if len(plan.changes) != 1:
        raise ValueError("this plan holds no change to send")
    change = plan.changes[0]
    if type(series_id) is not int or type(tvdb_id) is not int:
        raise ValueError("this plan names no series")
    if (
        change.field != "monitored"
        or type(change.new) is not bool
        or change.old is not plan.facts.get("monitored")
        or change.old is change.new
    ):
        raise ValueError("this plan's change is not one of monitored")
    return series_id, tvdb_id, change.new


def expected_request(plan: Plan) -> ExpectedRequest:
    """The one request ``plan`` may send."""
    series_id, _, monitored = _planned(plan)
    return ExpectedRequest(
        rule=SET_SERIES.name, body={"seriesIds": [series_id], "monitored": monitored}
    )


def meaning(plan: Plan) -> str:
    """What the change means, as Sonarr treats a monitored series (the description says the
    same)."""
    if plan.changes[0].new:
        return (
            "Sonarr's automatic release checks will then include this series again, and can "
            "download its monitored episodes."
        )
    return (
        "Sonarr's automatic release checks will then skip this series; downloads already started "
        "continue."
    )


def phrase(plan: Plan) -> str:
    """What a yes does, to begin the question with."""
    return "Start monitoring" if plan.changes[0].new else "Stop monitoring"


async def _seen(
    context: ApplyContext, instance: str, series_id: int, monitored: bool
) -> tuple[Change, ...]:
    """What the series looks like after a send with no answer; nothing where it cannot be read.
    That it is as asked does not show who made it so."""
    try:
        found_id, _, found = _checked(await _read_series(context, instance, series_id))
    except Exception:  # noqa: BLE001 - the outcome stays unknown whatever failed
        return ()
    if found_id != series_id:
        return (Change("id", series_id, found_id),)
    return (Change("monitored", monitored, found),)


async def apply(context: ApplyContext, plan: Plan) -> ApplyResult:
    """Send the request of :func:`expected_request` once, then read the series again. An error of
    the send is the write client's own, and passes through, but for a lost answer: the series is
    read once and what it shows is told with the unknown outcome."""
    series_id, tvdb_id, monitored = _planned(plan)
    request = expected_request(plan)
    # One instance: the one that was previewed.
    (instance,) = context.instances(KIND)
    try:
        await context.writer(instance).send(request.rule, body=request.body)
    except WriteUnknown:
        return ApplyResult(Outcome.UNKNOWN, await _seen(context, instance, series_id, monitored))
    try:
        found_id, found_tvdb, found = _checked(await _read_series(context, instance, series_id))
    except Exception:  # noqa: BLE001 - the change was answered; only the read back failed
        return ApplyResult(Outcome.APPLIED_UNVERIFIED)
    other = tuple(
        Change(field, sent, got)
        for field, sent, got in (("id", series_id, found_id), ("tvdbId", tvdb_id, found_tvdb))
        if sent != got
    )
    if other:
        return ApplyResult(Outcome.DRIFT, other)
    if found is not monitored:
        return ApplyResult(Outcome.DRIFT, (Change("monitored", monitored, found),))
    return ApplyResult(Outcome.APPLIED, (Change("monitored", monitored, found),))


SET_MONITORED: Final = ActionSpec(
    name="sonarr_set_monitored",
    title="Monitor or unmonitor a series",
    description=(
        "Monitors or unmonitors one series in Sonarr. The change itself starts no search and "
        "changes no season or episode setting. Sonarr's RSS checks for new releases skip an "
        "unmonitored series; once it is monitored they can download its monitored episodes. "
        "Unmonitoring removes no queued download, and if one fails Sonarr may search again and "
        "download a replacement, even for an unmonitored series. Sonarr may also search by "
        "itself for recently aired monitored episodes that a refresh adds to a monitored "
        "series. MCParr sends Sonarr the series' id and the monitored setting alone. Sonarr's "
        "auto tagging rules run when it saves the series, and can change its tags."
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
    plan_reads=("status", "series"),
    write_rules=(SET_SERIES,),
    targets_torrent=False,
    confirmer=Confirmer.PERSON,
    owner_may_delegate=True,
    idempotent=True,
)


# --- episodes -------------------------------------------------------------------------------------

SET_EPISODES: Final = WriteRule(
    name="sonarr_edit_episodes_monitored",
    method="PUT",
    path="/api/v3/episode/monitor",
    body=BodyKind.JSON,
    ids=IdList("episodeIds", cap=25),
    # Always sent: Sonarr reads a missing one as false.
    free_body={"monitored": Flag()},
)


class SetEpisodesInput(ToolInput):
    instance: arr_editor.Instance = None
    series_id: arr_editor.Id = Field(description="Sonarr's id of the series (sonarr_item: id)")
    tvdb_id: arr_editor.Id = Field(description="Its TheTVDB id (sonarr_item: tvdb_id)")
    episode_ids: Annotated[list[arr_editor.Id], Field(min_length=1, max_length=25)] = Field(
        description="Sonarr's ids of the episodes, as sonarr_item gives them for a season"
    )
    monitored: bool = Field(description="true to monitor them, false to unmonitor them")
    dry_run: arr_editor.DryRun = False
    confirm_token: arr_editor.ConfirmToken = None


def _episode(record: Mapping[str, Any]) -> tuple[int, int, str, bool]:
    """The season, number, shown title and ``monitored`` of an episode."""
    season = arr.whole(APP, record.get("seasonNumber"))
    number = arr.whole(APP, record.get("episodeNumber"))
    title, monitored = record.get("title"), record.get("monitored")
    if not isinstance(title, str) or type(monitored) is not bool:
        raise arr.unexpected(APP)
    return season, number, f"S{season:02d}E{number:02d} {title}".rstrip(), monitored


async def _episodes(
    context: PlanContext, instance: str, series_id: int, wanted: tuple[int, ...]
) -> dict[int, dict[str, Any]]:
    return await arr.read_children(
        context, APP, instance, "episodes", "seriesId", series_id, frozenset(wanted)
    )


async def plan_episodes(context: PlanContext, arguments: SetEpisodesInput) -> Plan:
    instance = arr.instance_of(context, APP, arguments.instance)
    started, app_name = await arr.read_status(context, APP, instance)
    item = await arr.plan_item(context, APP, instance, arguments.series_id, arguments.tvdb_id)
    asked = tuple(arguments.episode_ids)
    records = await _episodes(context, instance, item.id, asked)
    if set(records) != set(asked):
        raise PlanRefused(
            "not_in_series",
            "At least one of episode_ids is not an episode of this series. Look the episodes up "
            "with sonarr_item.",
        )
    found = sorted((*_episode(record), identity) for identity, record in records.items())
    wanted = arguments.monitored
    differ = [episode for episode in found if episode[3] is not wanted]
    return Plan(
        target=item.target(APP),
        changes=(Change("monitored", not wanted, wanted),) if differ else (),
        items=tuple(episode[2] for episode in differ),
        facts={
            "item_id": item.id,
            "public_id": item.public,
            "title": item.title,
            "series_monitored": item.monitored,
            "episodes": tuple((episode[4], episode[3]) for episode in found),
            "send": tuple(episode[4] for episode in differ),
            "app_started": started,
            "app_name": app_name,
        },
        no_change=not differ,
    )


def _planned_episodes(plan: Plan) -> tuple[int, int, tuple[int, ...], bool]:
    """The series id, the TheTVDB id, the episode ids and the new value a plan holds."""
    series_id, tvdb_id, change = arr.planned_item(plan, "monitored")
    send = plan.facts.get("send")
    if (
        type(tvdb_id) is not int
        or type(change.new) is not bool
        or not isinstance(send, tuple)
        or not send
    ):
        raise ValueError("this plan names no episodes to send")
    return series_id, tvdb_id, send, change.new


def expected_episodes(plan: Plan) -> ExpectedRequest:
    _, _, send, monitored = _planned_episodes(plan)
    return ExpectedRequest(
        rule=SET_EPISODES.name, body={"episodeIds": list(send), "monitored": monitored}
    )


def meaning_episodes(plan: Plan) -> str:
    if not plan.changes[0].new:
        return (
            "Sonarr's automatic release checks will then skip these episodes; downloads already "
            "started continue."
        )
    said = "Sonarr's automatic release checks can then download these episodes."
    if plan.facts.get("series_monitored") is False:
        said = (
            "The series is not monitored, so this has no effect on automatic downloads until the "
            "series is monitored."
        )
    return said


def phrase_episodes(plan: Plan) -> str:
    start = "Start" if plan.changes[0].new else "Stop"
    return f"{start} monitoring episodes of"


async def apply_episodes(context: ApplyContext, plan: Plan) -> ApplyResult:
    series_id, tvdb_id, send, monitored = _planned_episodes(plan)

    async def look(instance: str) -> Seen:
        _, other = await arr.look_at_item(context, APP, instance, series_id, tvdb_id)
        if other:
            return Seen(other, other)
        records = await _episodes(context, instance, series_id, send)
        held = sum(_episode(record)[3] is monitored for record in records.values())
        total = len(send)
        return arr.seen(
            Change("episodes_as_asked", f"{total} of {total}", f"{held} of {total}"),
            made=(Change("monitored", monitored, monitored),),
        )

    return await arr.send_once(context, APP, expected_episodes(plan), look)


SET_EPISODES_MONITORED: Final = ActionSpec(
    name="sonarr_set_episodes_monitored",
    title="Monitor or unmonitor episodes",
    description=(
        "Monitors or unmonitors up to 25 episodes of one series in Sonarr. Starts no search. "
        "Sonarr can then download monitored episodes of a monitored series. Unmonitoring stops no "
        "queued download; if one fails, Sonarr may search again."
    ),
    service=KIND,
    cls=ActionClass.LOCAL,
    effects=frozenset(),
    input_model=SetEpisodesInput,
    plan=plan_episodes,
    apply=apply_episodes,
    expected=expected_episodes,
    meaning=meaning_episodes,
    items_capped=True,
    phrase=phrase_episodes,
    own_words=True,
    plan_reads=("status", "series", "episodes"),
    write_rules=(SET_EPISODES,),
    targets_torrent=False,
    confirmer=Confirmer.PERSON,
    owner_may_delegate=True,
    idempotent=True,
)


# --- the search -----------------------------------------------------------------------------------

SEARCH: Final = arr_search.command_rule(KIND, "v3", "EpisodeSearch", "episodeIds")
SEARCHED: Final = arr_search.Kind(
    app=APP,
    singular="episode",
    plural="episodes",
    joined=", of ",
    rule=SEARCH,
    command="EpisodeSearch",
    key="episodeIds",
    finished=(
        re.compile(r"Episode search completed\. (?P<count>[0-9]{1,6}) reports downloaded\."),
    ),
    always=(arr_search.OTHER_EPISODES,),
)


class EpisodeWanted(ToolInput):
    series_id: arr_editor.Id = Field(description="Sonarr's id of the series (sonarr_item: id)")
    tvdb_id: arr_editor.Id = Field(description="Its TheTVDB id (sonarr_item: tvdb_id)")
    episode_id: arr_editor.Id = Field(
        description="Sonarr's id of the episode, as sonarr_item gives it for a season"
    )


class SearchEpisodesInput(ToolInput):
    instance: arr_editor.Instance = None
    episodes: Annotated[list[EpisodeWanted], Field(min_length=1, max_length=25)] = Field(
        description="The episodes to search for, each with its own series' two ids"
    )
    dry_run: arr_editor.DryRun = False
    confirm_token: arr_editor.ConfirmToken = None


async def plan_search(context: PlanContext, arguments: SearchEpisodesInput) -> Plan:
    instance = arr.instance_of(context, APP, arguments.instance)
    started, app_name = await arr.read_status(context, APP, instance)
    series: dict[tuple[int, int], arr.Item] = {}
    records: dict[int, dict[int, dict[str, Any]]] = {}
    for one in arguments.episodes:
        pair = (one.series_id, one.tvdb_id)
        if pair not in series:
            series[pair] = await arr.plan_item(context, APP, instance, *pair)
    queued: set[int] = set()
    queue_read = True
    for series_id in {one.series_id for one in arguments.episodes}:
        asked = frozenset(e.episode_id for e in arguments.episodes if e.series_id == series_id)
        records[series_id] = await arr.read_children(
            context, APP, instance, "episodes", "seriesId", series_id, asked
        )
        if set(records[series_id]) != asked:
            raise PlanRefused(
                "not_in_series",
                "At least one episode_id is not an episode of the series named with it. Look the "
                "episodes up with sonarr_item.",
            )
    wanted = []
    for one in arguments.episodes:
        item = series[(one.series_id, one.tvdb_id)]
        record = records[one.series_id][one.episode_id]
        season, _, name, monitored = _episode(record)
        arr_search.refuse_special(season)
        aired = record.get("airDateUtc")
        wanted.append(
            arr_search.Wanted(
                id=one.episode_id,
                identity=f"episode:{one.episode_id}:tvdb:{item.public}",
                name=name,
                parent=item.title,
                folder=arr.folder(item.record.get("path")),
                monitored=monitored and item.monitored,
                # One that does not say is taken to have a file.
                has_file=record.get("hasFile") is not False,
                cutoff=arr_search.cutoff_of(record.get("episodeFile")),
                out=arr_search.released(aired),
            )
        )
    for series_id, children in records.items():
        found, whole = await arr_search.queued(
            context, APP, instance, "seriesIds", series_id, "episodeId", frozenset(children)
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


SEARCH_EPISODE: Final = ActionSpec(
    name="sonarr_search_episode",
    title="Search for episodes",
    description=(
        "Makes Sonarr search your indexers for the episodes you name, 25 at most; it can download "
        "what it picks, also in place of a file you have. For several, of one series or more, put "
        "them all in one call. Specials (season 0) are refused, and there is no season or series "
        "search."
    ),
    service=KIND,
    cls=ActionClass.INDEXER,
    effects=frozenset({Effect.SEARCH}),
    input_model=SearchEpisodesInput,
    plan=plan_search,
    apply=apply_search,
    expected=expected_search,
    meaning=meaning_search,
    phrase=arr_search.phrase,
    outcome_words=arr_search.outcome_words(),
    own_words=True,
    plan_reads=("status", "series", "episodes", "queue", "command"),
    write_rules=(SEARCH,),
    targets_torrent=False,
    confirmer=Confirmer.PERSON,
    owner_may_delegate=True,
    at_once=True,
    plan_reasons=frozenset({PersonReason.MANY}),
    items_capped=True,
    items_word="episodes",
)


# --- the quality profile and tags -----------------------------------------------------------------


class SeriesProfileInput(ToolInput):
    instance: arr_editor.Instance = None
    series_id: arr_editor.Id = Field(description="Sonarr's id of the series (sonarr_item: id)")
    tvdb_id: arr_editor.Id = Field(description="Its TheTVDB id (sonarr_item: tvdb_id)")
    quality_profile: arr_editor.ProfileName = Field(
        max_length=100,
        description="The profile's name as Sonarr shows it; a wrong one gets the list",
    )
    dry_run: arr_editor.DryRun = False
    confirm_token: arr_editor.ConfirmToken = None


class SeriesTagsInput(ToolInput):
    instance: arr_editor.Instance = None
    series_id: arr_editor.Id = Field(description="Sonarr's id of the series (sonarr_item: id)")
    tvdb_id: arr_editor.Id = Field(description="Its TheTVDB id (sonarr_item: tvdb_id)")
    change: Literal["add", "remove"] = Field(description="add or remove the tags")
    tags: arr_editor.Labels = Field(description="Labels of tags Sonarr has and the owner allows")
    dry_run: arr_editor.DryRun = False
    confirm_token: arr_editor.ConfirmToken = None


SET_SERIES_PROFILE: Final = arr_editor.quality_profile_action(
    APP,
    SeriesProfileInput,
    "Set a series' quality profile",
    "Sets one series' quality profile in Sonarr, by name. Starts no search, but Sonarr's checks "
    "and imports can then download upgrades or other releases. Auto tagging can change tags.",
)

CHANGE_SERIES_TAGS: Final = arr_editor.change_tags_action(
    APP,
    SeriesTagsInput,
    "Add or remove a series' tags",
    "Adds or removes tags the owner allows on one Sonarr series (sonarr_create_tag makes new "
    "ones). Tags steer downloads, so this can start one or drop a waiting release. Auto tagging "
    "can change other tags.",
)

CREATE_SONARR_TAG: Final = arr_editor.create_tag_action(
    APP,
    "Create a Sonarr tag",
    "Creates one tag in Sonarr, on nothing, if the owner allows that label; sonarr_change_tags "
    "puts it on a series. An existing label changes nothing.",
)
