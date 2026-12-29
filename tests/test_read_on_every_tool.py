"""Every tool that reads on, read to its end by its own words alone (#580).

For each of the tools that page by ``offset`` or by a cursor there is a made-up list, a small page,
and a walk that goes only where the answer's hint says (:func:`mcparr.tools.fit.read_on_note`, as
the server words it). The walk has a hard bound on its steps, so a hint that leads nowhere fails
the test instead of looping. What it requires:

* it ends, with no row twice and each row the tool can reach once;
* the last page and a page past the end name no next page;
* for a list longer than the tool reads (queues, NPM, a log), it ends at what the tool reaches,
  and the last page says how to get at the rest where there is a way.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from deluge_server import Deluge
from deluge_server import torrent as deluge_torrent
from fake_transmission import FakeTransmission
from fake_transmission import torrent as transmission_torrent
from kind_harness import DictMemory, call
from sabnzbd_fixtures import FakeSab, hist, recent, slot
from test_answers_that_fit import specs
from test_kind_docker import ALLOWED, LIST, summary
from test_kind_emby import answers as emby_answers
from test_kind_emby import stop as emby_stop
from test_kind_jellyfin import answers as jellyfin_answers
from test_kind_jellyfin import stop as jellyfin_stop
from test_kind_kuma import METRICS
from test_kind_lidarr import ALBUM as LIDARR_ALBUM
from test_kind_lidarr import HISTORY as LIDARR_HISTORY
from test_kind_lidarr import QUEUE as LIDARR_QUEUE
from test_kind_npm import ACCESS_LISTS as ACCESS
from test_kind_npm import CERTS, CREDENTIALS, HOSTS, LISTS, answers, host
from test_kind_nzbget import entry as nzbget_entry
from test_kind_nzbget import group as nzbget_group
from test_kind_nzbget import run as nzbget_run
from test_kind_openaudible import install as oa_install
from test_kind_openaudible import record as oa_record
from test_kind_openaudible import run as oa_run
from test_kind_plex import container as plex_container
from test_kind_prowlarr import INDEXERS, STATUS
from test_kind_radarr import HISTORY as RADARR_HISTORY
from test_kind_radarr import MOVIE
from test_kind_radarr import QUEUE as RADARR_QUEUE
from test_kind_sonarr import EPISODE
from test_kind_sonarr import HISTORY as SONARR_HISTORY
from test_kind_sonarr import QUEUE as SONARR_QUEUE
from test_kind_tdarr_missing import CRUD, REPORTS, TABLES, TAGGED, FakeTdarr
from test_kind_tdarr_missing import ok as tdarr_ok
from test_kind_tracearr import API as TRACEARR_API
from test_kind_tracearr import HISTORY as TRACEARR_HISTORY
from test_kind_tracearr import VIOLATION, WATCHED
from test_read_on import (
    autobrr_answers,
    kuma_body,
    logs,
    qbit_answers,
    tautulli_answers,
    torrent,
)
from test_stack_timeline import timeline_run

from mcparr.kinds.autobrr import AUTOBRR
from mcparr.kinds.bazarr import BAZARR
from mcparr.kinds.calibreweb import CALIBREWEB
from mcparr.kinds.deluge import DELUGE
from mcparr.kinds.docker import DOCKER
from mcparr.kinds.emby import EMBY
from mcparr.kinds.jellyfin import JELLYFIN
from mcparr.kinds.kuma import KUMA
from mcparr.kinds.lidarr import LIDARR
from mcparr.kinds.maintainerr import MAINTAINERR
from mcparr.kinds.npm import NPM
from mcparr.kinds.plex import PLEX
from mcparr.kinds.prowlarr import PROWLARR
from mcparr.kinds.qbittorrent import QBITTORRENT
from mcparr.kinds.radarr import RADARR
from mcparr.kinds.readmeabook import READMEABOOK
from mcparr.kinds.sabnzbd import SABNZBD
from mcparr.kinds.seerr import SEERR
from mcparr.kinds.sonarr import SONARR
from mcparr.kinds.tautulli import TAUTULLI
from mcparr.kinds.tdarr import TDARR
from mcparr.kinds.tracearr import TRACEARR
from mcparr.kinds.transmission import TRANSMISSION
from mcparr.tools.fit import read_on_note
from mcparr.tools.registry import ToolOutput

pytestmark = pytest.mark.anyio

PAGE = 3  # a small page, so that every list takes many
FIFTH = 5  # a row's number is four digits in its token, ``Zq0005``

Run = Callable[[int, dict[str, Any]], Awaitable[ToolOutput]]


def token(n: int) -> str:
    return f"Zq{n:04d}"


def keys_in(output: ToolOutput, pattern: str = r"Zq(\d{4})") -> list[int]:
    """The numbers of the rows of a page, found in its list as JSON, in order."""
    found = output.items_field or output.cut_field
    assert found is not None
    shown = output.model_dump(mode="json")[found]
    return [int(m) for row in shown for m in re.findall(pattern, json.dumps(row))[:1]]


@dataclass(frozen=True)
class Case:
    tool: str
    run: Run
    pattern: str = r"Zq(\d{4})"
    count: int = 10  # not a multiple of the page, so the last page is a short one
    reach: Callable[[int], int] = lambda count: count
    long: int | None = None  # a list longer than the tool reads, and what is said of the rest
    rest: str | None = None
    cursor: bool = False
    # The numbers of the rows that can be got at, where they are not the first ``reach``.
    wanted: Callable[[int], list[int]] | None = None
    # The numbers of the rows of a page, where the pattern cannot find them.
    keys: Callable[[ToolOutput], list[int]] | None = None
    # The argument that sets the size of a page, and what a call needs besides.
    size: str = "limit"
    fixed: tuple[tuple[str, Any], ...] = ()


# --- the servarr apps ---------------------------------------------------------------------------


def paged(rows: list[dict[str, Any]], total: int | None = None) -> Callable[..., httpx.Response]:
    def serve(request: httpx.Request) -> httpx.Response:
        page, size = int(request.url.params["page"]), int(request.url.params["pageSize"])
        body = {
            "totalRecords": len(rows) if total is None else total,
            "records": rows[(page - 1) * size : page * size],
        }
        return httpx.Response(200, json=body)

    return serve


def queue_case(kind: Any, tool: str, path: str, template: dict[str, Any], rest: str) -> Case:
    async def run(count: int, arguments: dict[str, Any]) -> ToolOutput:
        rows = [{**template, "id": n, "title": token(n)} for n in range(count)]

        def serve(request: httpx.Request) -> httpx.Response:
            size = int(request.url.params["pageSize"])
            return httpx.Response(200, json={"totalRecords": count, "records": rows[:size]})

        output, _ = await call(kind, tool, {path: serve}, arguments)
        return output

    return Case(tool, run, long=800, reach=lambda count: min(count, 500), rest=rest)


def missing_case(kind: Any, tool: str, path: str, template: dict[str, Any]) -> Case:
    async def run(count: int, arguments: dict[str, Any]) -> ToolOutput:
        rows = [{**template, "id": n, "title": token(n)} for n in range(count)]
        output, _ = await call(kind, tool, {path: paged(rows)}, arguments)
        return output

    return Case(tool, run)


def history_case(kind: Any, tool: str, path: str, template: dict[str, Any]) -> Case:
    base = datetime(2026, 12, 20, tzinfo=UTC)

    async def run(count: int, arguments: dict[str, Any]) -> ToolOutput:
        rows = [
            {
                **template,
                "id": n,
                "sourceTitle": token(n),
                "date": (base - timedelta(minutes=n)).isoformat().replace("+00:00", "Z"),
            }
            for n in range(count)
        ]
        output, _ = await call(kind, tool, {path: paged(rows)}, arguments)
        return output

    return Case(tool, run)


SONARR_ROW = SONARR_QUEUE["records"][0]
CASES: list[Case] = [
    queue_case(SONARR, "sonarr_queue", "/api/v3/queue", SONARR_ROW, "series_id"),
    queue_case(RADARR, "radarr_queue", "/api/v3/queue", RADARR_QUEUE["records"][0], "movie_id"),
    queue_case(LIDARR, "lidarr_queue", "/api/v1/queue", LIDARR_QUEUE["records"][0], "artist_id"),
    missing_case(SONARR, "sonarr_missing", "/api/v3/wanted/missing", EPISODE),
    missing_case(RADARR, "radarr_missing", "/api/v3/wanted/missing", MOVIE),
    missing_case(LIDARR, "lidarr_missing", "/api/v1/wanted/missing", LIDARR_ALBUM),
    history_case(SONARR, "sonarr_history", "/api/v3/history", SONARR_HISTORY["records"][0]),
    history_case(RADARR, "radarr_history", "/api/v3/history", RADARR_HISTORY["records"][0]),
    history_case(LIDARR, "lidarr_history", "/api/v1/history", LIDARR_HISTORY["records"][0]),
]


def library_case(kind: Any, tool: str, path: str, row: Callable[[int], dict[str, Any]]) -> Case:
    """A whole library, answered at once: the tool pages what it read, sorted by title."""

    async def run(count: int, arguments: dict[str, Any]) -> ToolOutput:
        output, _ = await call(kind, tool, {path: [row(n) for n in range(count)]}, arguments)
        return output

    return Case(tool, run)


CASES += [
    library_case(
        RADARR,
        "radarr_movies",
        "/api/v3/movie",
        lambda n: {"id": n + 1, "title": token(n), "sortTitle": token(n).lower()},
    ),
    library_case(
        SONARR,
        "sonarr_series",
        "/api/v3/series",
        lambda n: {"id": n + 1, "title": token(n), "sortTitle": token(n).lower()},
    ),
    library_case(
        LIDARR,
        "lidarr_artists",
        "/api/v1/artist",
        lambda n: {"id": n + 1, "artistName": token(n), "sortName": token(n).lower()},
    ),
]


# --- the apps that give a whole list or their own pages -----------------------------------------


def _case(tool: str, pattern: str, run: Run, **more: Any) -> Case:  # a short way to write one
    return Case(tool, run, pattern=pattern, **more)


async def prowlarr_run(count: int, arguments: dict[str, Any]) -> ToolOutput:
    rows = [{**INDEXERS[0], "id": n + 1, "name": token(n)} for n in range(count)]
    answered = {"/api/v1/indexer": rows, "/api/v1/indexerstatus": STATUS}
    output, _ = await call(PROWLARR, "prowlarr_indexers", answered, arguments)
    return output


async def autobrr_run(count: int, arguments: dict[str, Any]) -> ToolOutput:
    output, _ = await call(AUTOBRR, "autobrr_releases", autobrr_answers(count), arguments)
    return output


async def qbittorrent_run(count: int, arguments: dict[str, Any]) -> ToolOutput:
    rows = [torrent(n) for n in range(count)]
    output, _ = await call(QBITTORRENT, "qbittorrent_torrents", qbit_answers(rows), arguments)
    return output


async def tautulli_run(count: int, arguments: dict[str, Any]) -> ToolOutput:
    output, _ = await call(TAUTULLI, "tautulli_history", tautulli_answers(count), arguments)
    return output


async def kuma_run(count: int, arguments: dict[str, Any]) -> ToolOutput:
    output, _ = await call(KUMA, "kuma_status", {METRICS: kuma_body(count)}, arguments)
    return output


async def containers_run(count: int, arguments: dict[str, Any]) -> ToolOutput:
    rows = [summary(f"container-{n:04d}", "running") for n in range(count)]
    output, _ = await call(DOCKER, "docker_containers", {LIST: rows}, arguments, options=ALLOWED)
    return output


async def logs_run(count: int, arguments: dict[str, Any]) -> ToolOutput:
    output, _ = await logs([f"{token(n)} line" for n in range(count)], arguments)
    return output


async def qbittorrent_log_run(count: int, arguments: dict[str, Any]) -> ToolOutput:
    from test_kind_qbittorrent_log import INFO_PATH, LOG, NO_TORRENTS, WARNING, Memory

    memory = Memory([(WARNING, f"{token(n)} line") for n in range(count)])
    answers = {LOG: memory, INFO_PATH: NO_TORRENTS}
    output, _ = await call(QBITTORRENT, "qbittorrent_log", answers, arguments)
    return output


def npm_case(tool: str, route: str, row: Callable[[int], dict[str, Any]], rest: str) -> Case:
    async def run(count: int, arguments: dict[str, Any]) -> ToolOutput:
        rows = [row(n) for n in range(count)]
        output, _ = await call(
            NPM, tool, answers(**{route: rows}), arguments, credentials=CREDENTIALS
        )
        return output

    return Case(tool, run, long=2_300, reach=lambda count: min(count, 2_000), rest=rest)


CASES += [
    _case("prowlarr_indexers", r"Zq(\d{4})", prowlarr_run),
    _case("autobrr_releases", r"S02E(\d{4})", autobrr_run),
    _case("qbittorrent_torrents", r"S01E(\d{4})", qbittorrent_run),
    _case("tautulli_history", r"Example Film (\d{4})", tautulli_run),
    _case("kuma_status", r"Monitor (\d{4})", kuma_run),
    _case("docker_containers", r"container-(\d{4})", containers_run),
    _case("qbittorrent_log", r"Zq(\d{4})", qbittorrent_log_run),
    Case(
        "docker_logs",
        logs_run,
        count=60,
        size="lines",
        fixed=(("container", "web"),),
        long=2_500,
        reach=lambda count: min(count, 2_000),
        rest="may exist",
        wanted=lambda count: list(range(count - min(count, 2_000), count)),
    ),
    npm_case(
        "npm_proxy_hosts", HOSTS, lambda n: host(n + 1, [f"{token(n)}.example.com"]), "NPM has"
    ),
    npm_case(
        "npm_certificates",
        CERTS,
        lambda n: {
            **__import__("test_kind_npm").CERTIFICATES[0],
            "id": n + 1,
            "nice_name": token(n),
        },
        "NPM has",
    ),
    npm_case(
        "npm_access_lists", LISTS, lambda n: {**ACCESS[0], "id": n + 1, "name": token(n)}, "NPM has"
    ),
]


async def deluge_run(count: int, arguments: dict[str, Any]) -> ToolOutput:
    items = [deluge_torrent(token(n), time_added=1_765_000_000 - n) for n in range(count)]
    server = Deluge({f"{n:040x}": item for n, item in enumerate(items, 1)})
    output, _ = await call(DELUGE, "deluge_torrents", {"/json": server}, arguments)
    return output


async def transmission_run(count: int, arguments: dict[str, Any]) -> ToolOutput:
    net = FakeTransmission(
        [transmission_torrent(n, name=token(n), addedDate=1_765_000_000 - n) for n in range(count)]
    )
    output, _ = await call(
        TRANSMISSION, "transmission_torrents", {"/transmission/rpc": net}, arguments
    )
    return output


def activity(
    kind: str, make: Callable[..., dict[str, Any]], path: str, start: str, size: str
) -> Run:
    """The activity log of a media server, newest first, served by ``start`` and ``size``."""
    base = datetime(2025, 12, 16, tzinfo=UTC)

    async def run(count: int, arguments: dict[str, Any]) -> ToolOutput:
        entries = [
            make((base - timedelta(minutes=n)).isoformat().replace("+00:00", "Z"))
            for n in range(count)
        ]

        def serve(request: httpx.Request) -> httpx.Response:
            at, many = int(request.url.params[start]), int(request.url.params[size])
            page = entries[at : at + many]
            return httpx.Response(200, json={"Items": page, "TotalRecordCount": len(entries)})

        if kind == "jellyfin":
            served = jellyfin_answers(**{path: serve})
            output, _ = await call(JELLYFIN, "jellyfin_history", served, arguments)
        else:
            served = emby_answers(**{path: serve})
            output, _ = await call(EMBY, "emby_history", served, arguments)
        return output

    return run


def minute(output: ToolOutput) -> list[int]:
    """The rows of a media server's log by the minute of their date, which counts them."""
    found = output.model_dump(mode="json")["items"]
    return [(datetime(2025, 12, 16, tzinfo=UTC) - _when(r["date"])).seconds // 60 for r in found]


def _when(text: str) -> datetime:
    return datetime.fromisoformat(text.replace("Z", "+00:00"))


async def nzbget_queue_run(count: int, arguments: dict[str, Any]) -> ToolOutput:
    groups = [nzbget_group(n + 1, token(n)) for n in range(count)]
    output: ToolOutput = await nzbget_run("nzbget_queue", arguments, results={"listgroups": groups})
    return output


async def nzbget_history_run(count: int, arguments: dict[str, Any]) -> ToolOutput:
    done = [
        nzbget_entry(n + 1, token(n), "SUCCESS/ALL", 1_766_000_000 - n * 60) for n in range(count)
    ]
    output: ToolOutput = await nzbget_run("nzbget_history", arguments, results={"history": done})
    return output


async def sabnzbd_queue_run(count: int, arguments: dict[str, Any]) -> ToolOutput:
    fake = FakeSab(queue=[slot(n, filename=token(n)) for n in range(count)])
    output, _ = await call(SABNZBD, "sabnzbd_queue", {"/api": fake}, arguments)
    return output


async def sabnzbd_history_run(count: int, arguments: dict[str, Any]) -> ToolOutput:
    fake = FakeSab(history=[hist(n, name=token(n)) for n in range(count)])
    output, _ = await call(SABNZBD, "sabnzbd_history", {"/api": fake}, arguments)
    return output


async def sabnzbd_warnings_run(count: int, arguments: dict[str, Any]) -> ToolOutput:
    # Newest first by time, so the row with the largest number is the oldest.
    fake = FakeSab(warnings=[recent(token(n), ago=60 + n) for n in range(count)])
    output, _ = await call(SABNZBD, "sabnzbd_warnings", {"/api": fake}, arguments)
    return output


def tracearr(tool: str, route: str, row: Callable[[int], dict[str, Any]]) -> Case:
    """A cursor list as Tracearr serves it: a cursor whenever the page was full, so that the next
    page can be empty."""

    async def run(count: int, arguments: dict[str, Any]) -> ToolOutput:
        rows = [row(n) for n in range(count)]

        def serve(request: httpx.Request) -> httpx.Response:
            given = request.url.params.get("cursor")
            at = int(given[1:]) if given else 0
            size = int(request.url.params.get("pageSize", "25"))
            page = rows[at : at + size]
            more = f"p{at + size}" if len(page) == size else None
            return httpx.Response(200, json={"data": page, "meta": {"nextCursor": more}})

        output, _ = await call(TRACEARR, tool, {f"{TRACEARR_API}{route}": serve}, arguments)
        return output

    return Case(tool, run, cursor=True)


CASES += [
    _case("deluge_torrents", r"Zq(\d{4})", deluge_run),
    _case("transmission_torrents", r"Zq(\d{4})", transmission_run),
    _case(
        "jellyfin_history",
        r"",
        activity("jellyfin", jellyfin_stop, "/System/ActivityLog/Entries", "startIndex", "limit"),
        keys=lambda output: minute(output),
    ),
    _case(
        "emby_history",
        r"",
        activity("emby", emby_stop, "/emby/System/ActivityLog/Entries", "StartIndex", "Limit"),
        keys=lambda output: minute(output),
    ),
    _case("nzbget_queue", r"Zq(\d{4})", nzbget_queue_run),
    _case("nzbget_history", r"Zq(\d{4})", nzbget_history_run),
    _case("sabnzbd_queue", r"Zq(\d{4})", sabnzbd_queue_run),
    _case("sabnzbd_history", r"Zq(\d{4})", sabnzbd_history_run),
    _case("sabnzbd_warnings", r"Zq(\d{4})", sabnzbd_warnings_run),
    tracearr(
        "tracearr_history",
        "/history",
        lambda n: {
            **TRACEARR_HISTORY["data"][0],
            "id": f"{n:032x}",
            "media_title": token(n),
            "show_title": None,
        },
    ),
    tracearr(
        "tracearr_watched",
        "/watched-media",
        lambda n: {**WATCHED["data"][0], "media_id": f"{n:032x}", "title": token(n)},
    ),
    tracearr(
        "tracearr_violations",
        "/violations",
        lambda n: {**VIOLATION, "id": f"{n:032x}", "rule": {"id": "r", "name": token(n)}},
    ),
]


# --- the lists of the media servers ---------------------------------------------------------------


def plex_case(tool: str, path: str, arguments: dict[str, Any], rows: str = "Metadata") -> Case:
    """A list of Plex as it pages: ``X-Plex-Container-Start`` and ``-Size``, and the whole list's
    ``totalSize`` with the place the page starts at."""

    async def run(count: int, asked: dict[str, Any]) -> ToolOutput:
        metadata = [
            {"ratingKey": n + 100, "type": "movie", "title": token(n), "year": 2020, "smart": "0"}
            for n in range(count)
        ]

        def serve(request: httpx.Request) -> httpx.Response:
            at = int(request.url.params["X-Plex-Container-Start"])
            many = int(request.url.params["X-Plex-Container-Size"])
            page = metadata[at : at + many]
            body = plex_container(size=len(page), totalSize=count, offset=at, **{rows: page})
            return httpx.Response(200, json=body)

        output, _ = await call(PLEX, tool, {path: serve}, {**asked, **arguments})
        return output

    return Case(tool, run, fixed=tuple((k, v) for k, v in arguments.items()))


def mediabrowser_case(kind: str, tool: str, rows: Callable[[int, int], dict[str, Any]]) -> Case:
    """A list of Jellyfin or Emby as ``/Items`` pages it: ``startIndex`` and ``limit``, and a
    ``TotalRecordCount`` of the whole list. ``rows`` makes the row of a number."""
    jelly = kind == "jellyfin"
    start, size, ids = ("startIndex", "limit", "ids") if jelly else ("StartIndex", "Limit", "Ids")
    box = "00000000000000000000000000000a05" if jelly else "5005"
    arguments = {"collection_id": box} if tool.endswith("_collection") else {}

    async def run(count: int, asked: dict[str, Any]) -> ToolOutput:
        entries = [rows(n, count) for n in range(count)]

        def serve(request: httpx.Request) -> httpx.Response:
            params = request.url.params
            if ids in params:  # the read of the collection itself, before its members
                row = {"Name": "A collection", "Id": box, "Type": "BoxSet", "ChildCount": count}
                return httpx.Response(200, json={"Items": [row], "TotalRecordCount": 1})
            at, many = int(params[start]), int(params[size])
            body = {
                "Items": entries[at : at + many],
                "TotalRecordCount": count,
                "StartIndex": at,
            }
            return httpx.Response(200, json=body)

        prefix = "" if jelly else "/emby"
        served = (jellyfin_answers if jelly else emby_answers)(**{f"{prefix}/Items": serve})
        output, _ = await call(JELLYFIN if jelly else EMBY, tool, served, {**asked, **arguments})
        return output

    return Case(tool, run, fixed=tuple(arguments.items()))


def box_set(n: int, count: int) -> dict[str, Any]:
    return {"Name": token(n), "Id": f"{n + 1:032x}", "Type": "BoxSet", "ChildCount": 2}


def film(n: int, count: int) -> dict[str, Any]:
    return {"Name": token(n), "Id": f"{n + 1:032x}", "Type": "Movie", "ProductionYear": 2020}


def emby_film(n: int, count: int) -> dict[str, Any]:
    return {"Name": token(n), "Id": str(n + 1), "Type": "Movie", "ProductionYear": 2020}


def emby_box_set(n: int, count: int) -> dict[str, Any]:
    return {"Name": token(n), "Id": str(n + 1), "Type": "BoxSet", "ChildCount": 2}


CASES += [
    plex_case("plex_recent", "/library/recentlyAdded", {}),
    plex_case("plex_collections", "/library/sections/1/collections", {"section_id": 1}),
    plex_case("plex_collection", "/library/collections/9001/items", {"rating_key": 9001}),
    mediabrowser_case("jellyfin", "jellyfin_recent", film),
    mediabrowser_case("jellyfin", "jellyfin_collections", box_set),
    mediabrowser_case("jellyfin", "jellyfin_collection", film),
    mediabrowser_case("emby", "emby_recent", emby_film),
    mediabrowser_case("emby", "emby_collections", emby_box_set),
    mediabrowser_case("emby", "emby_collection", emby_film),
]


def library_server_case(emby: bool, **arguments: Any) -> Case:
    """A media server's library list, read on by ``offset`` in either way the tool has: the server
    pages itself, or the tool scans the library (``played``) and cuts the page."""
    from test_library_played import Server, movie

    tool = "emby_library" if emby else "jellyfin_library"

    async def run(count: int, asked: dict[str, Any]) -> ToolOutput:
        movies = [movie(n + 1, day=1 + n % 28, Name=token(n)) for n in range(count)]
        if emby:
            for m in movies:
                m["Id"] = str(int(m["Id"], 16))
                m["MediaSources"][0]["Id"] = m["Id"]
        server = Server(emby, movies)
        output, _ = await call(server.kind, server.tool, server.answers(), {**asked, **arguments})
        return output

    return Case(tool, run, fixed=tuple(arguments.items()))


CASES += [
    library_server_case(False),
    library_server_case(True),
    library_server_case(False, played="nobody"),
    library_server_case(True, added_since="2026-12-01"),
]


# --- the lists of 0.6.2 (#586): the app's own start, or a page cut from what is read ------------


def uuid_of(n: int) -> str:
    return f"{n + 1:08x}-0000-4000-8000-000000000000"


async def autobrr_filters_run(count: int, arguments: dict[str, Any]) -> ToolOutput:
    rows = [
        {"id": n + 1, "name": token(n), "enabled": True, "priority": 0, "indexers": []}
        for n in range(count)
    ]
    output, _ = await call(AUTOBRR, "autobrr_filters", {"/api/filters": rows}, arguments)
    return output


def bazarr_case(tool_name: str, route: str, row: Callable[[int], dict[str, Any]]) -> Case:
    async def run(count: int, arguments: dict[str, Any]) -> ToolOutput:
        rows = [row(n) for n in range(count)]

        def serve(request: httpx.Request) -> httpx.Response:
            start, length = int(request.url.params["start"]), int(request.url.params["length"])
            assert length > 0  # 0 or less would answer every row
            return httpx.Response(200, json={"data": rows[start : start + length], "total": count})

        output, _ = await call(BAZARR, tool_name, {route: serve}, arguments)
        return output

    return Case(tool_name, run)


LANGUAGE = {"name": "English", "code2": "en", "forced": False, "hi": False}
CASES += [
    _case("autobrr_filters", r"Zq(\d{4})", autobrr_filters_run),
    bazarr_case(
        "bazarr_wanted",
        "/api/episodes/wanted",
        lambda n: {
            "seriesTitle": token(n),
            "episode_number": "1x1",
            "episodeTitle": "x",
            "missing_subtitles": [LANGUAGE],
            "sonarrEpisodeId": n + 1,
        },
    ),
    bazarr_case(
        "bazarr_history",
        "/api/episodes/history",
        lambda n: {
            "id": n + 1,
            "seriesTitle": token(n),
            "episode_number": "1x1",
            "episodeTitle": "x",
            "timestamp": "an hour ago",
            "description": "d",
            "action": 1,
            "language": LANGUAGE,
        },
    ),
]


def prowlarr_history_run(size_seen: list[int]) -> Run:
    async def run(count: int, arguments: dict[str, Any]) -> ToolOutput:
        rows = [
            {
                "id": n + 1,
                "eventType": "indexerQuery",
                "date": "2026-12-20T10:00:00Z",
                "indexerId": 1,
                "successful": True,
                "data": {"query": token(n)},
            }
            for n in range(count)
        ]

        def serve(request: httpx.Request) -> httpx.Response:
            page, size = int(request.url.params["page"]), int(request.url.params["pageSize"])
            size_seen.append(size)
            body = {"totalRecords": count, "records": rows[(page - 1) * size : page * size]}
            return httpx.Response(200, json=body)

        answered = {"/api/v1/history": serve, "/api/v1/indexer": [{"id": 1, "name": "Indexer"}]}
        output, _ = await call(PROWLARR, "prowlarr_history", answered, arguments)
        return output

    return run


PROWLARR_PAGES: list[int] = []
CASES.append(_case("prowlarr_history", r"Zq(\d{4})", prowlarr_history_run(PROWLARR_PAGES)))

CALIBRE_PAGE = 7  # books a page holds in the made-up Calibre-Web, which no `limit` below matches


def book_feed(rows: list[str], offset: int, size: int = CALIBRE_PAGE) -> bytes:
    more = offset + size < len(rows)
    link = f'<link rel="next" href="/opds/new?offset={offset + size}"/>' if more else ""
    return (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<feed xmlns="http://www.w3.org/2005/Atom">'
        f"<id>urn:uuid:2853dacf-ed79-42f5-8e8a-a7bb3d1ae6a2</id>{link}"
        f"{''.join(rows[offset : offset + size])}</feed>"
    ).encode()


def book(n: int) -> str:
    return (
        f"<entry><title>{token(n)}</title><id>urn:uuid:0b6f1c2e-6a59-4c1d-9b0e-{n:012d}</id>"
        "<updated>2026-12-10T08:00:00+00:00</updated></entry>"
    )


CALIBRE_ASKED: list[int] = []


async def calibre_recent_run(count: int, arguments: dict[str, Any]) -> ToolOutput:
    rows = [book(n) for n in range(count)]

    def serve(request: httpx.Request) -> httpx.Response:
        offset = int(request.url.params.get("offset", "0"))
        # Like Calibre-Web, which skips or repeats at any other place.
        assert offset % CALIBRE_PAGE == 0, offset
        CALIBRE_ASKED.append(offset)
        return httpx.Response(200, content=book_feed(rows, offset))

    answered = {"/opds/stats": {"books": count, "authors": 1, "categories": 1, "series": 1}}
    output, _ = await call(
        CALIBREWEB, "calibreweb_recent", {**answered, "/opds/new": serve}, arguments
    )
    return output


async def calibre_find_run(count: int, arguments: dict[str, Any]) -> ToolOutput:
    # Every match in one feed, with no paging, as ``feed_search`` answers.
    body = book_feed([book(n) for n in range(count)], 0, size=max(count, 1))
    answered = {"/opds/search": body}
    output, _ = await call(CALIBREWEB, "calibreweb_find", answered, {"words": "Zq", **arguments})
    return output


INGEST_ROOT = Path(tempfile.mkdtemp(prefix="mcparr-ingest-"))


async def calibre_ingest_run(count: int, arguments: dict[str, Any]) -> ToolOutput:
    folder = INGEST_ROOT / f"files-{count}"
    if not folder.exists():
        folder.mkdir()
        for n in range(count):
            path = folder / f"{token(n)}.epub"
            path.write_bytes(b"x")
            os.utime(path, (1_700_000_000 + n, 1_700_000_000 + n))  # the longest unchanged first
    output, _ = await call(CALIBREWEB, "calibreweb_ingest", {}, arguments, files=[folder])
    return output


CASES += [
    _case("calibreweb_recent", r"Zq(\d{4})", calibre_recent_run, count=20),
    Case(
        "calibreweb_find",
        calibre_find_run,
        pattern=r"Zq(\d{4})",
        fixed=(("words", "Zq"),),
    ),
    _case("calibreweb_ingest", r"Zq(\d{4})", calibre_ingest_run),
]


async def nzbget_messages_run(count: int, arguments: dict[str, Any]) -> ToolOutput:
    # NZBGet answers the last 1000 entries of its screen log, whatever its length.
    log = [
        {"ID": n + 1, "Kind": "WARNING", "Time": 1_766_000_000 + n, "Text": token(n)}
        for n in range(count)
    ][-1000:]
    output: ToolOutput = await nzbget_run("nzbget_messages", arguments, results={"log": log})
    return output


def openaudible_run(root: Path) -> Run:
    async def run(count: int, arguments: dict[str, Any]) -> ToolOutput:
        records = "".join(
            oa_record(n, n, "AudibleGUI", "idle", "x", level="WARNING") for n in range(count)
        )
        folder = root / f"log-{count}"
        folder.mkdir(exist_ok=True)
        status_path, log_path = oa_install(folder, oa_header() + records)
        output = await oa_run(status_path, log_path, **arguments)
        return output

    return run


def oa_header() -> str:
    return (
        '<?xml version="1.0" encoding="UTF-8" standalone="no"?>\n'
        '<!DOCTYPE log SYSTEM "logger.dtd">\n<log>\n'
    )


def oa_second(output: ToolOutput) -> list[int]:
    """The rows of the made-up log by the second of their time, which counts them."""
    found = output.model_dump(mode="json")["events"]
    return [int(e["time"][14:16]) * 60 + int(e["time"][17:19]) for e in found]


OPENAUDIBLE_ROOT = Path(tempfile.mkdtemp(prefix="mcparr-oa-"))
CASES += [
    _case(
        "nzbget_messages",
        r"Zq(\d{4})",
        nzbget_messages_run,
        long=1_200,
        rest="not reached",
        wanted=lambda count: list(range(max(0, count - 1_000), count)),
    ),
    _case(
        "openaudible_status",
        r"",
        openaudible_run(OPENAUDIBLE_ROOT),
        size="limit",
        keys=oa_second,
    ),
]


def maintainerr_case(tool_name: str, row: Callable[[int], dict[str, Any]], pattern: str) -> Case:
    async def run(count: int, arguments: dict[str, Any]) -> ToolOutput:
        output, _ = await call(
            MAINTAINERR,
            tool_name,
            {"/api/collections/overlay-data": row_list(count, row)},
            arguments,
        )
        return output

    return _case(tool_name, pattern, run)


def row_list(count: int, row: Callable[[int], dict[str, Any]]) -> list[dict[str, Any]]:
    return [row(n) for n in range(count)]


CASES += [
    maintainerr_case(
        "maintainerr_collections",
        lambda n: {
            "id": n + 1,
            "title": token(n),
            "type": "movie",
            "libraryId": "1",
            "isActive": True,
            "arrAction": 0,
            "deleteAfterDays": 7,
            "media": [],
        },
        r"Zq(\d{4})",
    ),
]


async def maintainerr_pending_run(count: int, arguments: dict[str, Any]) -> ToolOutput:
    collection = {
        "id": 1,
        "title": "Old",
        "type": "movie",
        "libraryId": "1",
        "isActive": True,
        "arrAction": 0,
        "deleteAfterDays": 7,
        "media": [
            {"tmdbId": 1000 + n, "addDate": f"2026-01-{n // 24 + 1:02d}T{n % 24:02d}:00:00Z"}
            for n in range(count)
        ],
    }
    answered = {"/api/collections/overlay-data": [collection]}
    output, _ = await call(MAINTAINERR, "maintainerr_pending", answered, arguments)
    return output


CASES.append(
    _case(
        "maintainerr_pending",
        r'"tmdb_id": (\d{4})',
        maintainerr_pending_run,
        wanted=lambda count: list(range(1000, 1000 + count)),
    )
)


def readmeabook_run(count: int, arguments: dict[str, Any]) -> Awaitable[ToolOutput]:
    rows = [
        {
            "id": uuid_of(n),
            "type": "audiobook",
            "status": "pending",
            "audiobook": {"title": token(n), "author": "Author"},
            "createdAt": "2026-12-01T00:00:00Z",
        }
        for n in range(count)
    ]

    def serve(request: httpx.Request) -> httpx.Response:
        params = request.url.params
        take = int(params["take"])
        start = 0
        if "cursor" in params:
            ids = [r["id"] for r in rows]
            start = ids.index(params["cursor"]) + 1 if params["cursor"] in ids else len(rows)
        page = rows[start : start + take]
        more = start + take < len(rows)
        counts = {"all": count, "active": count, "waiting": 0, "completed": 0, "failed": 0}
        body = {
            "success": True,
            "requests": page,
            "nextCursor": page[-1]["id"] if more else None,
            "counts": {**counts, "cancelled": 0},
        }
        return httpx.Response(200, json=body)

    async def go() -> ToolOutput:
        output, _ = await call(
            READMEABOOK, "readmeabook_requests", {"/api/requests": serve}, arguments
        )
        return output

    return go()


async def readmeabook_requests_run(count: int, arguments: dict[str, Any]) -> ToolOutput:
    return await readmeabook_run(count, arguments)


CASES.append(_case("readmeabook_requests", r"Zq(\d{4})", readmeabook_requests_run, cursor=True))


def seerr_run(tmdb: bool) -> Run:
    async def run(count: int, arguments: dict[str, Any]) -> ToolOutput:
        rows = [
            {
                "id": 1000 + n,
                "type": "movie",
                "status": 2,
                "media": {"tmdbId": 7 if n % 2 == 0 or not tmdb else 8},
                "requestedBy": {"displayName": "Ann", "userType": 2},
                "createdAt": "2026-12-01T00:00:00Z",
            }
            for n in range(count)
        ]

        def serve(request: httpx.Request) -> httpx.Response:
            take, skip = int(request.url.params["take"]), int(request.url.params["skip"])
            body = {
                "pageInfo": {"results": count, "pageSize": take},
                "results": rows[skip : skip + take],
            }
            return httpx.Response(200, json=body)

        given = {**arguments, **({"tmdb_id": 7} if tmdb else {})}
        output, _ = await call(SEERR, "seerr_requests", {"/api/v1/request": serve}, given)
        return output

    return run


CASES += [
    _case(
        "seerr_requests",
        r'"request_id": (\d{4})',
        seerr_run(False),
        wanted=lambda c: list(range(1000, 1000 + c)),
    ),
    Case(
        "seerr_requests",
        seerr_run(True),
        pattern=r'"request_id": (\d{4})',
        count=600,
        fixed=(("tmdb_id", 7),),
        wanted=lambda count: list(range(1000, 1000 + count, 2)),
        reach=lambda count: count,
    ),
]

TDARR_WORLDS: dict[int, tuple[Any, DictMemory]] = {}


async def tdarr_run(count: int, arguments: dict[str, Any]) -> ToolOutput:
    if "offset" not in arguments:  # the first call of a walk: a table not judged yet
        world = FakeTdarr()
        for n in range(count):
            world.file(
                f"fp-{n:04d}",
                1_766_000_000_000 - n,
                tdarr_ok(5000 + n * 100, 1306.0),
                streams=TAGGED,
            )
        TDARR_WORLDS[count] = (world, DictMemory())
    world, memory = TDARR_WORLDS[count]
    output, _ = await call(
        TDARR,
        "tdarr_missing_video",
        {
            CRUD: world.handle,
            TABLES: world.handle,
            REPORTS: world.handle,
            **{
                f"/api/v2/job-reports/{fp}-{n}": world.handle
                for fp, jobs in world.jobs.items()
                for n in range(len(jobs))
            },
        },
        arguments,
        memory=memory,
    )
    return output


CASES.append(_case("tdarr_missing_video", r"fp-(\d{4})", tdarr_run))


# --- the walk -----------------------------------------------------------------------------------


CASES += [_case("stack_timeline", r"zq(\d{4})", timeline_run)]


def numbers(case: Case, output: ToolOutput) -> list[int]:
    return case.keys(output) if case.keys is not None else keys_in(output, case.pattern)


def expected(case: Case, count: int) -> list[int]:
    return case.wanted(count) if case.wanted is not None else list(range(case.reach(count)))


async def walk(case: Case, count: int, page: int = PAGE) -> tuple[list[int], int, ToolOutput]:
    """The rows read by following the hint alone, the number of steps, and the last answer. The
    bound on the steps is the pages the list takes, and a few more: a hint that leads nowhere
    fails here instead of looping."""
    spec = specs()[case.tool]
    seen: list[int] = []
    promised = False  # the last hint did not say the next page may be empty
    arguments: dict[str, Any] = {case.size: page}
    bound = count // page + 6
    for step in range(1, bound + 1):
        output = await case.run(count, dict(arguments))
        seen.extend(numbers(case, output))
        # The sentence that names an offset is the hint alone: no sentence of the tool names one.
        assert not any("offset" in said for said in output.own_notes()), case.tool
        if promised:
            assert numbers(case, output), f"{case.tool}: the hint led to a page with no row"
        model = spec.input_model.model_validate_json(json.dumps({**arguments, **dict(case.fixed)}))
        hint = read_on_note(output, model)
        if hint is None:
            return seen, step, output
        promised = ";" not in hint
        if case.cursor:
            cursor = getattr(output, "next_cursor", None)
            assert cursor, f"{case.tool}: a hint with no cursor to go with it"
            assert cursor != arguments.get("cursor"), f"{case.tool}: the same cursor again"
            arguments["cursor"] = cursor
            continue
        found = re.fullmatch(r"Ask with offset=(\d+) to read on(?:; [a-z ]+)?\.", hint)
        assert found, f"{case.tool}: {hint}"
        following = int(found[1])
        assert following > arguments.get("offset", 0), f"{case.tool}: {hint} goes nowhere"
        arguments["offset"] = following
    raise AssertionError(f"{case.tool}: {bound} steps and the hints still lead on")


def test_every_tool_that_reads_on_has_a_case() -> None:
    reading = {n for n, s in specs().items() if s.input_model.pages_by is not None}
    assert {c.tool for c in CASES} == reading


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.tool)
async def test_the_hint_alone_reads_the_list_to_its_end_each_row_once(case: Case) -> None:
    seen, steps, last = await walk(case, case.count)
    assert sorted(seen) == expected(case, case.count), case.tool
    assert len(seen) == len(set(seen)), f"{case.tool}: a row came twice"
    assert steps >= 2, f"{case.tool}: the list fits one page of {PAGE}"
    spec = specs()[case.tool]
    if not case.cursor:
        # A page past the end holds no row and names no next page.
        far = {case.size: PAGE, "offset": case.reach(case.count)}
        past = await case.run(case.count, far)
        assert numbers(case, past) == [], case.tool
        model = spec.input_model.model_validate_json(json.dumps({**far, **dict(case.fixed)}))
        assert read_on_note(past, model) is None, f"{case.tool}: a hint past the end"
    plain = spec.input_model.model_validate_json(json.dumps(dict(case.fixed)))
    assert read_on_note(last, plain) is None


@pytest.mark.parametrize("case", [c for c in CASES if not c.cursor], ids=lambda c: c.tool)
async def test_a_last_page_cut_for_size_names_where_to_read_on(case: Case) -> None:
    """A page that holds the end of its list, cut as :func:`mcparr.tools.fit.fit` cuts it: the
    offset it names leads to exactly the rows that were cut, and no others (#624)."""
    spec = specs()[case.tool]
    count = min(case.count, 20)  # small enough to be one page
    for start in (0, PAGE):  # the whole list at once, and a later page that reaches its end
        arguments: dict[str, Any] = {case.size: 50}
        if start:
            arguments["offset"] = start
        model = spec.input_model.model_validate_json(json.dumps({**arguments, **dict(case.fixed)}))
        output = await case.run(count, dict(arguments))
        assert output.resume_offset(model) is None, f"{case.tool}: not a last page"
        whole_page = numbers(case, output)
        assert len(whole_page) > 1, case.tool
        for kept in range(1, len(whole_page)):
            shorter = output.first(kept)
            following = shorter.resume_offset(model)
            assert following is not None, f"{case.tool}: cut to {kept}, no offset named"
            rest = await case.run(count, {**arguments, "offset": following})
            first, second = numbers(case, shorter), numbers(case, rest)
            # A log keeps its newest lines, and the offset leads to the older ones.
            joined = second + first if output.newest_last else first + second
            assert joined == whole_page, f"{case.tool}: cut to {kept}, offset={following}"


@pytest.mark.parametrize("case", [c for c in CASES if c.long], ids=lambda c: c.tool)
async def test_a_list_longer_than_the_tool_reads_ends_and_says_how_to_get_at_the_rest(
    case: Case,
) -> None:
    assert case.long is not None
    seen, _, last = await walk(case, case.long, page=100 if case.tool != "docker_logs" else 500)
    assert sorted(seen) == expected(case, case.long), case.tool
    said = "\n".join([last.text(), *last.own_notes()])
    assert case.rest is not None
    assert case.rest in said, f"{case.tool}: the last page does not say {case.rest!r}"


async def test_a_full_page_of_a_cursor_list_says_the_next_may_be_empty_and_a_short_one_none() -> (
    None
):
    case = next(c for c in CASES if c.tool == "tracearr_history")
    spec = specs()[case.tool]
    full = await case.run(10, {"limit": 3})
    short = await case.run(2, {"limit": 3})
    arguments = spec.input_model.model_validate_json('{"limit": 3}')
    assert read_on_note(full, arguments) == (
        "Pass its next_cursor as cursor to read on; the next page may be empty."
    )
    assert read_on_note(short, arguments) is None


async def test_names_from_an_app_cannot_hide_the_hint() -> None:
    """A monitor called ``offset=3`` is app text: the hint is made from the answer's own numbers."""
    named = kuma_body(10).replace(b"Monitor 0002", b"Aaa offset=3 title")
    output, _ = await call(KUMA, "kuma_status", {METRICS: named}, {"limit": 3})
    spec = specs()["kuma_status"]
    hint = read_on_note(output, spec.input_model.model_validate_json('{"limit": 3}'))
    assert hint == "Ask with offset=3 to read on."
    assert "offset=3" in output.text()


def test_the_next_offset_is_never_the_one_asked_with_nor_past_the_most_the_tool_takes() -> None:
    from test_answers_that_fit import too_big

    spec = specs()["kuma_status"]
    page = too_big(
        spec.output_model, "items" if "items" in spec.output_model.model_fields else "monitors"
    )
    top = 1_000_000  # the largest ``offset`` of kuma_status
    asked = spec.input_model.model_validate_json(json.dumps({"offset": top - 1}))
    assert page.model_copy(update={"truncated": True, "returned": 0}).resume_offset(asked) is None
    assert page.model_copy(update={"truncated": True, "returned": 1}).resume_offset(asked) == top
    assert page.model_copy(update={"truncated": True, "returned": 2}).resume_offset(asked) is None
    assert page.model_copy(update={"truncated": False, "returned": 2}).resume_offset(asked) is None
