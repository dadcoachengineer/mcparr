"""Threadfin (PRD sections 4 and 5): whether its tuner answers, and what its playlists hold now.

Threadfin (MIT; ``src/webserver.go``, ``src/hdhr.go``, ``src/struct-hdhr.go``,
``src/struct-webserver.go``, ``src/system.go`` and ``src/data.go``, read 2026-12-22 at commit
6b9c0cc, version 1.2.40) is an M3U proxy that shows IPTV playlists to a media server as an
HDHomeRun tuner. It has no API key. Three requests are on the list, none of which makes Threadfin
fetch a playlist or a guide or change anything it stores:

- ``GET /discover.json`` (``Index`` and ``getDiscover``): the tuner's version and ``TunerCount``.
  It needs no setting and no login. ``DeviceAuth`` is Threadfin's lower-case app name.
- ``GET /lineup_status.json`` (``getLineupStatus``): ``ScanInProgress``, which Threadfin sets to 1
  while it rebuilds its channel database from the playlists it has already stored.
- ``POST /api/`` with the body ``{"cmd":"status"}`` (``API``): the number of streams in its
  playlists, of those that pass its filters, and of channels mapped to its guide, and its guide
  source. The API is off by default (``defaults["api"] = false``): the instance's ``api_status``
  option says the operator turned it on. Its other ``cmd`` values (``update.m3u``,
  ``update.hdhr``, ``update.xmltv``, ``update.xepg``) download playlists and guides, so the rule
  pins the body to ``cmd`` alone, to ``status``. With "authentication for the API" on, Threadfin
  wants a login first: MCParr never logs in, and says the API refused it.

Not on the list: ``GET /lineup.json`` (it writes Threadfin's streaming-URL cache file, and its
stream URLs are built from the playlists' own), ``/m3u/`` and ``/xmltv/`` (the generated playlist
and guide, with every channel and its address), ``/stream/`` (it opens a stream), and ``/data/``,
the web interface's socket: its ``getServerConfig`` answer holds the settings, with each
playlist's source address, which can carry an account's login. That answer alone holds the number
of clients streaming now, so MCParr cannot say how many of the tuners are in use, and no read
gives the time of a playlist's or guide's last update.

Returned: the version, the tuner count, whether a rebuild is running, and from the API the three
counts and the guide source, each parsed as a number or a word. ``BaseURL``, ``LineupURL``,
``DeviceID`` and ``FriendlyName`` of ``/discover.json`` and ``url.dvr``, ``url.m3u`` and
``url.xepg`` of the API are never returned: they hold the host the request named, and nothing a
person asks. No text of Threadfin's reaches the model, so there is nothing to fence: an API answer
that is not the expected one is reported by a fixed word, never by its ``err`` text.
"""

from __future__ import annotations

from enum import StrEnum
from typing import Annotated, Final

from pydantic import BaseModel, ConfigDict, Field

from mcparr.config import KindSchema
from mcparr.kinds.base import Probe, ServiceKind, clean_version
from mcparr.kinds.common import (
    InstanceInput,
    as_dict,
    choose_instance,
    flag,
    get_json,
    unexpected,
    whole,
    word,
)
from mcparr.outbound.client import ServiceClient, ServiceError
from mcparr.outbound.rules import BodyKind, RequestList, RequestRule
from mcparr.tools.registry import ToolContext, ToolError, ToolOutput, ToolSpec

KIND: Final = "threadfin"

# ``System.AppName``: ``DeviceAuth`` in ``/discover.json``, which another HDHomeRun emulator (xTeVe
# says ``xteve``) or a real tuner does not send.
APP_NAME: Final = "threadfin"
# ``httpStatusError(w, r, 423)`` when ``Settings.API`` is false.
API_OFF: Final = 423
# More than any playlist has: Threadfin's own counts are lengths of lists in memory.
MAX_COUNT: Final = 10_000_000


class Options(BaseModel):
    model_config = ConfigDict(extra="forbid")

    api_status: Annotated[
        bool,
        Field(
            title="Read Threadfin's status API",
            description=(
                "Turn on only if the API is on in Threadfin's settings and its API sign-in is "
                "off: MCParr then also reads the number of streams and channels (it sends the "
                "status command and no other). With it off, MCParr reads the tuner alone"
            ),
        ),
    ] = False


SCHEMA: Final = KindSchema(
    name=KIND, credential_parts=frozenset(), required_parts=frozenset(), options=Options
)

REQUESTS: Final = RequestList(
    kind=KIND,
    rules=(
        RequestRule("discover", "GET", "/discover.json"),
        RequestRule("lineup_status", "GET", "/lineup_status.json"),
        RequestRule(
            "api_status",
            "POST",
            "/api/",
            body=BodyKind.JSON,
            fixed_body={"cmd": "status"},
        ),
    ),
)


def _count(value: object) -> int | None:
    number = whole(value)
    return number if number is not None and 0 <= number <= MAX_COUNT else None


def _tuner(data: dict[str, object], instance: str) -> tuple[str | None, int | None]:
    """The version and tuner count of a ``/discover.json`` answer, or ToolError if it is not
    Threadfin's."""
    if data.get("DeviceAuth") != APP_NAME:
        raise ToolError(f"{KIND} instance {instance!r}: the answer is not Threadfin's")
    return clean_version(data.get("FirmwareVersion")), _count(data.get("TunerCount"))


async def probe(client: ServiceClient) -> Probe:
    data = as_dict(await get_json(client, "discover"), KIND, client.instance)
    version, _ = _tuner(data, client.instance)
    return Probe(version=version)


class Api(StrEnum):
    not_asked = "not_asked"
    read = "read"
    off = "off"
    refused = "refused"


class Status(ToolOutput):
    instance: str
    version: str | None
    tuner_count: int | None = Field(
        description="How many streams Threadfin lets the media server open at once (its Tuner "
        "setting)"
    )
    rebuilding: bool | None = Field(
        description="Whether Threadfin is rebuilding its channel database from its playlists now"
    )
    api: Api = Field(
        description="not_asked: the instance's api_status option is off; read: the counts below "
        "are Threadfin's; off: its API is off in its settings; refused: its API wanted a sign-in "
        "or refused the status command"
    )
    playlist_streams: int | None = Field(
        description="Streams in all its playlists (None unless api is read). 0 means no playlist "
        "has loaded"
    )
    filtered_streams: int | None = Field(
        description="Of those, streams that pass its filters. Not viewers"
    )
    mapped_channels: int | None = Field(
        description="Channels that are on, not hidden and mapped to its guide: the ones the "
        "media server is given. 0 with streams in its playlists means none is mapped"
    )
    guide_source: str | None = Field(description="Its guide source, such as XEPG or PMS")

    def text(self) -> str:
        parts = [f"{KIND} {self.instance}: tuner {self.version or 'version unknown'}"]
        if self.tuner_count is not None:
            parts.append(f"{self.tuner_count} tuner slot(s)")
        if self.rebuilding:
            parts.append("rebuilding its channel database now")
        line = ", ".join(parts)
        if self.api is Api.read:
            return (
                f"{line}; {self.playlist_streams} streams in its playlists, "
                f"{self.filtered_streams} after its filters, {self.mapped_channels} channels "
                f"mapped to its guide (source {self.guide_source or 'unknown'})"
            )
        notes = {
            Api.not_asked: "stream counts not read (the api_status option is off)",
            Api.off: "stream counts unavailable: its API is off in its settings",
            Api.refused: "stream counts unavailable: its API wanted a sign-in",
        }
        return f"{line}; {notes[self.api]}"


async def _api(client: ServiceClient) -> tuple[Api, dict[str, object]]:
    """The status answer of Threadfin's API, or why there is none."""
    try:
        data = as_dict(await get_json(client, "api_status"), KIND, client.instance)
    except ServiceError as error:
        if error.status == API_OFF:
            return Api.off, {}
        raise
    return (Api.read, data) if flag(data.get("status")) is True else (Api.refused, {})


async def status(context: ToolContext, arguments: InstanceInput) -> Status:
    instance = choose_instance(context, KIND, arguments.instance)
    options = context.options(instance)
    wants_api = isinstance(options, Options) and options.api_status
    client = context.client(instance)
    try:
        tuner = as_dict(await get_json(client, "discover"), KIND, instance)
        lineup = as_dict(await get_json(client, "lineup_status"), KIND, instance)
        api, counts = await _api(client) if wants_api else (Api.not_asked, {})
    finally:
        await client.aclose()
    version, tuner_count = _tuner(tuner, instance)
    scanning = whole(lineup.get("ScanInProgress"))
    # Threadfin leaves a count of 0 out of its answer (``omitempty``), so a count that is not there
    # is 0. Every answer to a status command holds its version, so one without is not a status.
    if api is Api.read and "version.threadfin" not in counts:
        raise unexpected(KIND, instance)
    return Status(
        instance=instance,
        version=version,
        tuner_count=tuner_count,
        rebuilding=scanning == 1 if scanning in (0, 1) else None,
        api=api,
        playlist_streams=(_count(counts.get("streams.all", 0)) if api is Api.read else None),
        filtered_streams=(_count(counts.get("streams.active", 0)) if api is Api.read else None),
        mapped_channels=(_count(counts.get("streams.xepg", 0)) if api is Api.read else None),
        guide_source=word(counts.get("epg.source")) if api is Api.read else None,
    )


TOOLS: Final = (
    ToolSpec(
        name="threadfin_status",
        title="Threadfin status",
        description=(
            "Whether Threadfin's tuner answers, its version, how many streams it lets the media "
            "server open at once, and whether it is rebuilding its channel database now. If the "
            "instance's api_status option is on, also how many streams are in its playlists, how "
            "many pass its filters and how many channels are mapped to its guide (0 streams "
            "means no playlist loaded; streams with 0 mapped channels means the media server has "
            "none to tune). Not how many are watching now, and not when a playlist or guide was "
            "last updated: Threadfin gives neither to a read that is safe to send. No playlist "
            "or guide is fetched and no address is returned."
        ),
        service=KIND,
        input_model=InstanceInput,
        output_model=Status,
        run=status,
        requests=("discover", "lineup_status", "api_status"),
    ),
)

THREADFIN: Final = ServiceKind(
    schema=SCHEMA,
    request_list=REQUESTS,
    probe=probe,
    probe_requests=("discover",),
    tools=TOOLS,
)
