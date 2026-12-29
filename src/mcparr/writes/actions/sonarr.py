"""``sonarr_set_monitored``: monitor or unmonitor one series in Sonarr.

The change is ``PUT /api/v3/series/editor`` with ``{"seriesIds": [id], "monitored": bool}`` and
nothing else. Confirmed in Sonarr's source (https://github.com/Sonarr/Sonarr, tag
``v4.0.20.3014``, under ``src/``):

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

A full ``PUT /api/v3/series/{id}`` is not used: it stores the whole object the body holds, and
its seasons without their images (``Sonarr.Api.V3/Series/SeasonResource.cs``, ``ToModel``).

The body names the series by Sonarr's id alone. The plan compares ``tvdbId`` just before the
send, and the read back compares it again: an id that a restored database gives to another series
between the second plan and the send is found by the read back (``tvdbId``), not before.
"""

from __future__ import annotations

import json
import re
from typing import Annotated, Any, Final

from pydantic import Field

from mcparr.kinds.common import InstanceName
from mcparr.outbound.client import ServiceError
from mcparr.outbound.rules import BodyKind, _json_value
from mcparr.tools.registry import ToolInput
from mcparr.writes.classes import ActionClass, Confirmer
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


def _instance(context: PlanContext, wanted: str | None) -> str:
    names = context.instances(KIND)
    if wanted is None and len(names) == 1:
        return names[0]
    if wanted is not None and wanted in names:
        return wanted
    raise PlanRefused(
        "no_instance",
        "There is no enabled Sonarr instance of that name, or there is more than one and none "
        "was named.",
    )


def _unexpected() -> PlanRefused:
    return PlanRefused("unexpected_answer", "Sonarr's answer was not what MCParr expects.")


def _object(content: bytes) -> dict[str, Any]:
    """The JSON object an answer holds: no key twice (letter case apart, as Sonarr reads them)
    and no number that is not finite."""
    found = _json_value(content)
    value = found[0] if found is not None else None
    if not isinstance(value, dict) or len(value) != len({key.casefold() for key in value}):
        raise _unexpected()
    try:
        json.dumps(value, allow_nan=False)
    except (ValueError, RecursionError):
        raise _unexpected() from None
    return value


async def _read_series(context: PlanContext, instance: str, series_id: int) -> dict[str, Any]:
    client = context.client(instance)
    try:
        response = await client.send("series", path={"id": series_id})
    finally:
        await client.aclose()
    return _object(response.content)


async def _read_status(context: PlanContext, instance: str) -> tuple[str, str]:
    """When the app started and what it calls itself. A restored or restarted Sonarr gives other
    values, which ends an earlier preview."""
    client = context.client(instance)
    try:
        response = await client.send("status")
    finally:
        await client.aclose()
    status = _object(response.content)
    if status.get("appName") != "Sonarr":
        raise PlanRefused("not_sonarr", "The app at this instance's address is not Sonarr.")
    started, name = status.get("startTime"), status.get("instanceName")
    if not isinstance(started, str) or not started or not isinstance(name, str):
        raise _unexpected()
    return started, name


def _checked(series: dict[str, Any]) -> tuple[int, int, bool]:
    """The id, the TheTVDB id and ``monitored`` of a series."""
    series_id, tvdb_id, monitored = series.get("id"), series.get("tvdbId"), series.get("monitored")
    if type(series_id) is not int or type(tvdb_id) is not int or type(monitored) is not bool:
        raise _unexpected()
    return series_id, tvdb_id, monitored


def _title(title: str, year: int) -> str:
    """The title with the year, which Sonarr leaves out of most titles."""
    if year <= 0 or re.search(rf"\({year}\)\s*$", title):
        return title
    return f"{title} ({year})"


def _folder(path: object) -> str:
    """The last part of the series' folder, never the folders above it."""
    if not isinstance(path, str):
        return ""
    return re.split(r"[/\\]", path.rstrip("/\\"))[-1]


async def plan(context: PlanContext, arguments: SetMonitoredInput) -> Plan:
    instance = _instance(context, arguments.instance)
    started, app_name = await _read_status(context, instance)
    try:
        series = await _read_series(context, instance, arguments.series_id)
    except ServiceError as error:
        if error.status != 404:
            raise
        raise PlanRefused("not_found", "Sonarr has no series with this series_id.") from None
    series_id, tvdb_id, monitored = _checked(series)
    title, year = series.get("title"), series.get("year")
    if not isinstance(title, str) or not title or type(year) is not int:
        raise _unexpected()
    if series_id != arguments.series_id:
        raise _unexpected()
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
            title=_title(title, year),
            path_tail=_folder(series.get("path")),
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
    plan_reads=("status", "series"),
    write_rules=(SET_SERIES,),
    targets_torrent=False,
    confirmer=Confirmer.PERSON,
    owner_may_delegate=True,
    idempotent=True,
)
