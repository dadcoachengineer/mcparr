"""The count a cut gives of the rows that follow (#585) is said only by a tool that has shown
that its ``total`` counts the rows ``offset`` counts. Real tools are walked page by page, also
with a filter, and the number is compared with the rows that really follow."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

import httpx
import pytest
from deluge_server import Deluge
from deluge_server import torrent as deluge_torrent
from fake_transmission import FakeTransmission
from fake_transmission import torrent as transmission_torrent
from kind_harness import call
from sabnzbd_fixtures import FakeSab, hist, slot
from test_answers_that_fit import specs
from test_kind_lidarr import ALBUM as LIDARR_ALBUM
from test_kind_npm import CREDENTIALS as NPM_CREDENTIALS
from test_kind_npm import HOSTS as NPM_HOSTS
from test_kind_npm import answers as npm_answers
from test_kind_npm import host as npm_host
from test_kind_nzbget import entry as nzbget_entry
from test_kind_nzbget import group as nzbget_group
from test_kind_nzbget import run as nzbget_run
from test_kind_sonarr import EPISODE
from test_read_on_every_tool import CASES, PAGE, Case, expected, keys_in, paged, token

from mcparr.kinds.deluge import DELUGE
from mcparr.kinds.lidarr import LIDARR
from mcparr.kinds.npm import NPM
from mcparr.kinds.prowlarr import PROWLARR
from mcparr.kinds.sabnzbd import SABNZBD
from mcparr.kinds.sonarr import SONARR
from mcparr.kinds.transmission import TRANSMISSION
from mcparr.tools.fit import _following
from mcparr.tools.registry import ToolOutput

pytestmark = pytest.mark.anyio

# The tools that say it, each walked below with no filter or with one. A tool is not in this
# list until someone has shown that its total and its offset count the same rows.
SAYS_IT = frozenset(
    {
        "sonarr_queue", "radarr_queue", "lidarr_queue",
        "sonarr_missing", "radarr_missing", "lidarr_missing",
        "sonarr_history", "radarr_history", "lidarr_history",
        "sabnzbd_queue", "sabnzbd_history", "sabnzbd_warnings", "nzbget_queue", "nzbget_history",
        "docker_containers", "kuma_status", "prowlarr_indexers", "qbittorrent_torrents",
        "deluge_torrents", "transmission_torrents", "autobrr_releases",
        "stack_timeline",
        "npm_proxy_hosts", "npm_certificates", "npm_access_lists",
        "radarr_movies", "sonarr_series", "lidarr_artists",
        "plex_recent", "plex_collections", "plex_collection",
        "jellyfin_collections", "jellyfin_collection", "emby_collections", "emby_collection",
        "autobrr_filters", "bazarr_wanted", "prowlarr_history", "maintainerr_collections",
        "maintainerr_pending", "calibreweb_find", "calibreweb_ingest",
    }
)  # fmt: skip

# The tools that page by offset and say nothing of what follows a cut, and why. A tool that is in
# neither list fails the test below: someone has to decide.
SILENT: dict[str, str] = {
    "jellyfin_history": "its total is the stops found in one call, and offset counts log entries",
    "emby_history": "its total is the stops found in one call, and offset counts log entries",
    "tautulli_history": "with a title text its total counts plays, not matches: what follows a "
    "cut cannot be said in matches",
    "docker_logs": "a log has no total",
    "jellyfin_recent": "it leaves out rows the server sent (a box set among the films), so the "
    "rows it lists are fewer than the rows offset counts",
    "emby_recent": "it leaves out rows the server sent (a box set among the films), so the rows "
    "it lists are fewer than the rows offset counts",
    "jellyfin_library": "its total is a bound, not a count, when `played` or a date filter is "
    "set, and offset counts rows of the filtered list that a check then drops",
    "emby_library": "its total is a bound, not a count, when `played` or a date filter is set, "
    "and offset counts rows of the filtered list that a check then drops",
    "bazarr_history": "its total is counted without the join its rows have, so they may differ",
    "calibreweb_recent": "the feed gives no count: the total is known only at the last page",
    "nzbget_messages": "no total once the log holds 1000 entries, where offset stops",
    "openaudible_status": "it has no total: the events come from the end of a log",
    "seerr_requests": "with tmdb_id, offset counts the requests read and the rows are the matches",
    "tdarr_missing_video": "its suspects are those judged so far, which grow as calls go on",
    "qbittorrent_log": "its count is `messages`, its own field, which is exact, and next_offset "
    "leads on; the cut note adds no count of its own",
}

Run = Callable[[int, dict[str, Any]], Awaitable[ToolOutput]]


def says_it() -> frozenset[str]:
    return frozenset(
        name
        for name, spec in specs().items()
        if spec.input_model.pages_by == "offset" and spec.output_model.counts_offset_rows
    )


def test_only_the_tools_that_were_walked_say_how_many_follow() -> None:
    assert says_it() == SAYS_IT
    assert not SAYS_IT & SILENT.keys()


def test_every_tool_that_pages_by_offset_says_it_or_has_a_reason_to_be_silent() -> None:
    paged_by_offset = {n for n, s in specs().items() if s.input_model.pages_by == "offset"}
    assert paged_by_offset == SAYS_IT | SILENT.keys()


async def walked(
    run: Run, tool: str, count: int, extra: dict[str, Any], pattern: str = r"Zq(\d{4})"
) -> list[tuple[int, int | None, int]]:
    """Each page of a read by the hint alone: its first offset, what a cut to its first row says
    follows (None if it says nothing), and the rows that really follow that row."""
    model = specs()[tool].input_model
    pages: list[tuple[int, list[int], int | None]] = []
    offset = 0
    for _ in range(count + 3):
        arguments = {"limit": PAGE, "offset": offset, **extra}
        output = await run(count, dict(arguments))
        rows = keys_in(output, pattern)
        if not rows:
            break
        parsed = model.model_validate_json(json.dumps(arguments))
        following = _following(output, parsed, 1)
        pages.append((offset, rows, following[0] if following else None))
        offset += len(rows)
    every = sum(len(rows) for _, rows, _ in pages)
    before, found = 0, []
    for start, rows, said in pages:
        found.append((start, said, every - (before + 1)))
        before += len(rows)
    return found


async def check(
    run: Run,
    tool: str,
    count: int,
    extra: dict[str, Any],
    rows: int,
    pattern: str = r"Zq(\d{4})",
    *,
    may_be_silent: bool = False,
) -> None:
    found = await walked(run, tool, count, extra, pattern)
    assert found, tool
    assert sum(1 for _ in found) >= 2
    for start, said, really in found:
        if said is None and may_be_silent:
            continue  # an unknown total (a filter the app does not count) is not said
        assert said == really, f"{tool} {extra}: at {start} it says {said}, {really} follow"
    assert found[0][2] == rows - 1, f"{tool} {extra}: the walk read {found[0][2] + 1} rows"


@pytest.mark.parametrize("case", [c for c in CASES if c.tool in SAYS_IT], ids=lambda c: c.tool)
async def test_the_count_of_a_cut_is_what_follows_for_each_tool_that_says_it(case: Case) -> None:
    rows = len(expected(case, case.count))
    await check(case.run, case.tool, case.count, dict(case.fixed), rows, case.pattern)


def test_every_tool_that_says_it_has_a_walk() -> None:
    walked_here = {c.tool for c in CASES} | {f.tool for f in FILTERS}
    assert walked_here >= SAYS_IT


# --- with a filter --------------------------------------------------------------------------


def sonarr_missing_run(count: int, arguments: dict[str, Any]) -> Awaitable[ToolOutput]:
    rows = [
        {**EPISODE, "id": n, "title": token(n), "seriesId": 7 if n % 2 == 0 else 8}
        for n in range(count)
    ]

    async def go() -> ToolOutput:
        output, _ = await call(
            SONARR, "sonarr_missing", {"/api/v3/wanted/missing": paged(rows)}, arguments
        )
        return output

    return go()


def lidarr_missing_run(count: int, arguments: dict[str, Any]) -> Awaitable[ToolOutput]:
    rows = [
        {**LIDARR_ALBUM, "id": n, "title": token(n), "artistId": 7 if n % 3 == 0 else 8}
        for n in range(count)
    ]

    async def go() -> ToolOutput:
        output, _ = await call(
            LIDARR, "lidarr_missing", {"/api/v1/wanted/missing": paged(rows)}, arguments
        )
        return output

    return go()


def sab_queue_run(count: int, arguments: dict[str, Any]) -> Awaitable[ToolOutput]:
    fake = FakeSab(
        queue=[slot(n, filename=token(n), cat="tv" if n % 2 else "movies") for n in range(count)]
    )

    async def go() -> ToolOutput:
        output, _ = await call(SABNZBD, "sabnzbd_queue", {"/api": fake}, arguments)
        return output

    return go()


def sab_history_run(count: int, arguments: dict[str, Any]) -> Awaitable[ToolOutput]:
    fake = FakeSab(
        history=[hist(n, name=token(n), category="tv" if n % 2 else "movies") for n in range(count)]
    )

    async def go() -> ToolOutput:
        output, _ = await call(SABNZBD, "sabnzbd_history", {"/api": fake}, arguments)
        return output

    return go()


def nzbget_history_run(count: int, arguments: dict[str, Any]) -> Awaitable[ToolOutput]:
    done = [
        nzbget_entry(
            n + 1, token(n), "SUCCESS/ALL" if n % 2 == 0 else "FAILURE/PAR", 1_766_000_000 - n * 60
        )
        for n in range(count)
    ]

    async def go() -> ToolOutput:
        output: ToolOutput = await nzbget_run(
            "nzbget_history", arguments, results={"history": done}
        )
        return output

    return go()


async def deluge_run(count: int, arguments: dict[str, Any]) -> ToolOutput:
    items = [
        deluge_torrent(token(n), time_added=1_765_000_000 - n, label="tv" if n % 2 else "movies")
        for n in range(count)
    ]
    server = Deluge({f"{n:040x}": item for n, item in enumerate(items, 1)})
    output, _ = await call(DELUGE, "deluge_torrents", {"/json": server}, arguments)
    return output


async def transmission_run(count: int, arguments: dict[str, Any]) -> ToolOutput:
    net = FakeTransmission(
        [
            transmission_torrent(
                n,
                name=token(n),
                addedDate=1_765_000_000 - n,
                labels=["tv"] if n % 2 else ["movies"],
            )
            for n in range(count)
        ]
    )
    output, _ = await call(
        TRANSMISSION, "transmission_torrents", {"/transmission/rpc": net}, arguments
    )
    return output


async def npm_hosts_run(count: int, arguments: dict[str, Any]) -> ToolOutput:
    rows = [
        npm_host(n + 1, [f"{'odd' if n % 2 else 'even'}-{token(n)}.example.com"])
        for n in range(count)
    ]

    def serve(request: httpx.Request) -> httpx.Response:
        wanted = request.url.params.get("query")
        found = [r for r in rows if wanted is None or wanted in r["domain_names"][0]]
        return httpx.Response(200, json=found)

    output, _ = await call(
        NPM,
        "npm_proxy_hosts",
        npm_answers(**{NPM_HOSTS: serve}),
        arguments,
        credentials=NPM_CREDENTIALS,
    )
    return output


async def nzbget_queue_filtered_run(count: int, arguments: dict[str, Any]) -> ToolOutput:
    """Half of the downloads share one download id; the filter asks for that one's code, read
    from an unfiltered call as the assistant would."""
    groups = [
        nzbget_group(
            n + 1,
            token(n),
            Parameters=[{"Name": "drone", "Value": "a" * 40 if n % 2 == 0 else f"{n:040x}"}],
        )
        for n in range(count)
    ]
    if arguments.get("download") == "dl-aaaaaaaaa":
        whole: Any = await nzbget_run(
            "nzbget_queue", {"limit": 500}, results={"listgroups": groups}
        )
        arguments = {**arguments, "download": whole.items[0].download}
    output: ToolOutput = await nzbget_run("nzbget_queue", arguments, results={"listgroups": groups})
    return output


async def prowlarr_event_run(count: int, arguments: dict[str, Any]) -> ToolOutput:
    """Every other event is a query; Prowlarr counts and pages the rows of the type asked for."""
    rows = [
        {
            "id": n + 1,
            "eventType": "indexerQuery" if n % 2 == 0 else "releaseGrabbed",
            "date": "2026-12-20T10:00:00Z",
            "indexerId": 1,
            "successful": True,
            "data": {"query": token(n)},
        }
        for n in range(count)
    ]

    def serve(request: httpx.Request) -> httpx.Response:
        wanted = request.url.params.get("eventType")
        kept = [r for r in rows if wanted is None or r["eventType"] == "indexerQuery"]
        page, size = int(request.url.params["page"]), int(request.url.params["pageSize"])
        body = {"totalRecords": len(kept), "records": kept[(page - 1) * size : page * size]}
        return httpx.Response(200, json=body)

    answered = {"/api/v1/history": serve, "/api/v1/indexer": [{"id": 1, "name": "Indexer"}]}
    output, _ = await call(PROWLARR, "prowlarr_history", answered, arguments)
    return output


@dataclass(frozen=True)
class Filter:
    tool: str
    run: Run
    extra: dict[str, Any]
    rows: int  # how many of the 20 rows the filter keeps
    pattern: str = r"Zq(\d{4})"
    may_be_silent: bool = False  # the tool does not count what a filter keeps, and says so


def by_case(tool: str) -> Run:
    return next(c.run for c in CASES if c.tool == tool)


FILTERS: list[Filter] = [
    Filter("sonarr_missing", sonarr_missing_run, {"series_id": 7}, 10),
    Filter("lidarr_missing", lidarr_missing_run, {"artist_id": 7}, 7),
    Filter("sabnzbd_queue", sab_queue_run, {"category": "tv"}, 10),
    Filter("sabnzbd_history", sab_history_run, {"category": "movies"}, 10),
    Filter("nzbget_history", nzbget_history_run, {"outcome": "FAILURE"}, 10),
    Filter("nzbget_queue", nzbget_queue_filtered_run, {"download": "dl-aaaaaaaaa"}, 10),
    Filter("kuma_status", by_case("kuma_status"), {"status": "up"}, 8, r"Monitor (\d{4})"),
    Filter(
        "qbittorrent_torrents",
        by_case("qbittorrent_torrents"),
        {"category": "movies"},
        7,
        r"S01E(\d{4})",
        may_be_silent=True,
    ),
    Filter(
        "autobrr_releases",
        by_case("autobrr_releases"),
        {"push_status": "approved"},
        20,
        r"S02E(\d{4})",
        may_be_silent=True,
    ),
    Filter("deluge_torrents", deluge_run, {"category": "movies"}, 10),
    Filter("transmission_torrents", transmission_run, {"category": "movies"}, 10),
    Filter("npm_proxy_hosts", npm_hosts_run, {"search": "odd"}, 10),
    Filter("prowlarr_history", prowlarr_event_run, {"event": "indexerQuery"}, 10),
]


@pytest.mark.parametrize("one", FILTERS, ids=lambda f: f"{f.tool} {f.extra}")
async def test_the_count_of_a_cut_is_right_with_a_filter(one: Filter) -> None:
    await check(
        one.run, one.tool, 20, one.extra, one.rows, one.pattern, may_be_silent=one.may_be_silent
    )
