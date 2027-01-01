"""Sonarr's request list (R1), its tools' projections (R4, R5) and their arguments (R3)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from kind_harness import FAKE_KEY, call, dumped, tool
from pydantic import ValidationError

from mcparr import reasons
from mcparr.kinds import KINDS
from mcparr.kinds.sonarr import REQUESTS, SONARR, Items
from mcparr.outbound.rules import RequestNotAllowed
from mcparr.tools.registry import BadArguments, ToolError, UnexpectedAnswer

pytestmark = pytest.mark.anyio

BASE = "http://192.0.2.10:8989"

STATUS = {
    "appName": "Sonarr",
    "instanceName": "Sonarr",
    "version": "4.0.20.3014",
    "branch": "main",
    "startTime": "2026-12-16T08:00:00Z",
    "startupPath": "/app/sonarr/bin",
    "appData": "/config",
    "urlBase": "/sonarr",
    "authentication": "forms",
}
HEALTH = [
    {
        "source": "IndexerStatusCheck",
        "type": "warning",
        "message": "Indexers unavailable: see http://192.0.2.50/api?apikey=fake-api-key-1111",
        "wikiUrl": "https://wiki.example.com/sonarr#indexers",
    }
]
SERIES = {
    "id": 7,
    "title": "Example Show",
    "sortTitle": "example show",
    "alternateTitles": [{"title": "Beispielserie"}],
    "year": 2021,
    "status": "continuing",
    "monitored": True,
    "network": "Example Network",
    "tvdbId": 123456,
    "imdbId": "tt0000001",
    "path": "/tv/Example Show",
    "rootFolderPath": "/tv",
    "added": "2024-01-02T03:04:05Z",
    "nextAiring": "2026-12-20T01:00:00Z",
    "statistics": {
        "seasonCount": 3,
        "episodeCount": 30,
        "episodeFileCount": 28,
        "sizeOnDisk": 123456789,
    },
}
EPISODE = {
    "seriesId": 7,
    "seasonNumber": 2,
    "episodeNumber": 5,
    "title": "The <b>Fifth</b>‮ One",
    "airDateUtc": "2026-12-15T01:00:00Z",
    "hasFile": False,
    "monitored": True,
    "overview": "A long plot summary.",
    "series": SERIES,
}
QUEUE: dict[str, Any] = {
    "page": 1,
    "pageSize": 2,
    "totalRecords": 3,
    "records": [
        {
            "title": "Example.Show.S02E05.1080p.WEB-DL",
            "series": SERIES,
            "episode": EPISODE,
            "status": "downloading",
            "trackedDownloadStatus": "warning",
            "trackedDownloadState": "importPending",
            "protocol": "torrent",
            "size": 1500000000,
            "sizeleft": 500000000,
            "estimatedCompletionTime": "2026-12-16T09:00:00Z",
            "added": "2026-12-16T07:00:00Z",
            "downloadClient": "qBittorrent",
            "indexer": "Example Indexer",
            "downloadId": "ABCDEF0123456789ABCDEF0123456789ABCDEF01",
            "outputPath": "/downloads/complete/Example.Show.S02E05",
            "errorMessage": "Import failed, path http://user:pw@192.0.2.60/x",
            "statusMessages": [
                {"title": "One", "messages": ["No files found are eligible for import"]}
            ],
        },
        {"title": "Other", "status": "queued"},
    ],
}
HISTORY: dict[str, Any] = {
    "sortKey": "date",
    "sortDirection": "descending",
    "totalRecords": 1,
    "records": [
        {
            "date": "2026-12-16T07:00:00Z",
            "eventType": "grabbed",
            "sourceTitle": "Example.Show.S02E05.1080p.WEB-DL",
            "quality": {"quality": {"name": "WEBDL-1080p"}},
            "downloadId": "ABCDEF0123456789ABCDEF0123456789ABCDEF01",
            "data": {
                "indexer": "Example Indexer",
                "nzbInfoUrl": "https://indexer.example.com/details?apikey=fake-api-key-2222",
                "downloadUrl": "https://tracker.example.com/announce/fake-passkey-3333",
            },
            "series": SERIES,
            "episode": EPISODE,
        }
    ],
}
MISSING = {"totalRecords": 120, "records": [{**EPISODE, "lastSearchTime": None}]}


async def test_the_request_list_is_exactly_these_reads() -> None:
    assert {(r.method, r.path) for r in REQUESTS.rules} == {
        ("GET", "/api/v3/system/status"),
        ("GET", "/api/v3/command/{id:int}"),
        ("GET", "/api/v3/health"),
        ("GET", "/api/v3/queue"),
        ("GET", "/api/v3/queue/status"),
        ("GET", "/api/v3/history"),
        ("GET", "/api/v3/wanted/missing"),
        ("GET", "/api/v3/calendar"),
        ("GET", "/api/v3/diskspace"),
        ("GET", "/api/v3/rootfolder"),
        # For the actions on tags and quality profiles.
        ("GET", "/api/v3/tag"),
        ("GET", "/api/v3/qualityprofile"),
        ("GET", "/api/v3/series"),
        ("GET", "/api/v3/series/{id:int}"),
        ("GET", "/api/v3/episode"),
    }
    assert KINDS["sonarr"] is SONARR


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/v3/series/lookup?term=example"),  # a TVDB search
        ("GET", "/api/v3/series/lookup"),
        ("POST", "/api/v3/command"),  # every search, refresh and rescan
        ("GET", "/api/v3/release?episodeId=1"),  # an indexer search
        ("GET", "/api/v3/indexer"),
        ("POST", "/api/v3/system/restart"),
        ("POST", "/api/v3/history/failed/1"),
        ("GET", "/api/v3/queue/details"),
        ("GET", "/api/v3/history/since"),
        ("GET", "/api/v3/history/since?date=2026-12-01"),
        ("GET", "/api/v3/history/series?seriesId=7"),
        ("GET", "/api/v3/history?seriesIds=7&episodeId=3"),
        ("GET", "/api/v3/history/episode?episodeId=7"),
        ("GET", "/api/v3/series/7/extra"),
        ("GET", "/api/v3/calendar?tags=1&start=x&end=y"),
    ],
)
async def test_any_other_request_is_refused(method: str, path: str) -> None:
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(httpx.Request(method, BASE + path))


async def test_the_api_key_goes_in_its_header() -> None:
    _, context = await call(
        SONARR, "sonarr_status", {"/api/v3/system/status": STATUS, "/api/v3/health": []}
    )
    assert {r.headers["X-Api-Key"] for r in context.sent} == {FAKE_KEY}
    assert all(FAKE_KEY not in str(r.url) for r in context.sent)


async def test_status_shows_the_version_and_redacted_fenced_health() -> None:
    output, _ = await call(
        SONARR, "sonarr_status", {"/api/v3/system/status": STATUS, "/api/v3/health": HEALTH}
    )
    body = dumped(output)
    assert '"version": "4.0.20.3014"' in body
    for leaked in ("/config", "/app/sonarr", "/sonarr", "192.0.2.50", "fake-api-key-1111", "wiki"):
        assert leaked not in body
    [issue] = output.model_dump()["health"]
    assert issue["source"] == "IndexerStatusCheck"
    assert issue["message"].startswith("<<untrusted:sonarr.health.message>>")


async def test_queue_projects_each_download_without_ids_or_paths() -> None:
    output, context = await call(SONARR, "sonarr_queue", {"/api/v3/queue": QUEUE}, {"limit": 2})
    first_sent = context.sent[0]
    assert dict(first_sent.url.params) == {
        "page": "1",
        "pageSize": "500",
        "includeSeries": "true",
        "includeEpisode": "true",
        "includeUnknownSeriesItems": "true",
    }
    data = output.model_dump()
    assert (data["total"], data["returned"], data["truncated"]) == (3, 2, True)
    assert len(context.sent) == 1
    # Three are queued and two came back: nothing is claimed of how many are which.
    assert (data["known_total"], data["unknown_total"]) == (None, None)
    first = data["items"][0]
    assert first["unknown"] is False
    assert (first["item"]["season"], first["item"]["episode"]) == (2, 5)
    assert first["tracked_state"] == "importPending"
    assert (
        first["release"] == "<<untrusted:sonarr.queue.title>>Example.Show.S02E05.1080p.WEB-DL<</>>"
    )
    # Escaped markup and a stripped bidi override (R5).
    assert "&lt;b&gt;Fifth&lt;/b&gt; One" in first["item"]["title"]
    assert "‮" not in first["item"]["title"]
    assert first["messages"] == [
        "<<untrusted:sonarr.queue.message>>No files found are eligible for import<</>>"
    ]
    body = dumped(output)
    for leaked in ("ABCDEF0123456789", "/downloads", "192.0.2.60", "user:pw", "/tv/"):
        assert leaked not in body


async def test_history_maps_the_event_filter_and_never_returns_its_data() -> None:
    output, context = await call(
        SONARR,
        "sonarr_history",
        {"/api/v3/history": HISTORY},
        {"event": "downloadFailed", "limit": 10},
    )
    [sent] = context.sent
    assert sent.url.params["eventType"] == "4"
    assert sent.url.params["sortDirection"] == "descending"
    [event] = output.model_dump()["items"]
    assert (event["event"], event["quality"]) == ("grabbed", "WEBDL-1080p")
    body = dumped(output)
    for leaked in ("indexer.example.com", "fake-api-key-2222", "fake-passkey-3333", "ABCDEF01"):
        assert leaked not in body


async def test_an_unknown_event_is_refused_before_any_request() -> None:
    with pytest.raises(ValidationError):
        tool(SONARR, "sonarr_history").input_model.model_validate_json('{"event": "refresh"}')


async def test_missing_reports_the_total_beyond_the_page() -> None:
    output, _ = await call(SONARR, "sonarr_missing", {"/api/v3/wanted/missing": MISSING})
    data = output.model_dump()
    assert (data["total"], data["returned"], data["truncated"]) == (120, 1, True)
    assert data["items"][0]["air_date"] == "2026-12-15T01:00:00Z"


async def test_calendar_asks_for_a_window_around_today() -> None:
    output, context = await call(
        SONARR,
        "sonarr_calendar",
        {"/api/v3/calendar": [EPISODE]},
        {"days_back": 1, "days_ahead": 3},
    )
    params = context.sent[0].url.params
    assert params["unmonitored"] == "false"
    assert params["start"] < params["end"]
    assert params["start"].endswith("T00:00:00Z")
    assert output.model_dump()["items"][0]["has_file"] is False


async def test_item_by_id_and_by_a_title_in_the_library() -> None:
    by_id, context = await call(SONARR, "sonarr_item", {"/api/v3/series/7": SERIES}, {"id": 7})
    assert context.sent[0].url.path == "/api/v3/series/7"
    [series] = by_id.model_dump()["items"]
    assert (series["episodes"], series["episodes_with_files"]) == (30, 28)
    assert "/tv" not in dumped(by_id)

    other = {
        **SERIES,
        "id": 8,
        "title": "Unrelated",
        "sortTitle": "unrelated",
        "alternateTitles": [],
    }
    by_title, context = await call(
        SONARR, "sonarr_item", {"/api/v3/series": [SERIES, other]}, {"title": "BEISPIEL"}
    )
    assert context.sent[0].url.path == "/api/v3/series"
    assert [s["id"] for s in by_title.model_dump()["items"]] == [7]


@pytest.mark.parametrize("arguments", [{}, {"id": 7, "title": "x"}, {"id": 0}, {"id": "7"}])
async def test_item_needs_exactly_one_valid_id_or_title(arguments: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        tool(SONARR, "sonarr_item").input_model.model_validate_json(json.dumps(arguments))


async def test_an_instance_is_named_when_there_are_several() -> None:
    answers = {"/api/v3/system/status": STATUS, "/api/v3/health": []}
    with pytest.raises(ToolError, match="name the sonarr instance"):
        await call(SONARR, "sonarr_status", answers, instances=("main", "anime"))
    output, _ = await call(
        SONARR, "sonarr_status", answers, {"instance": "anime"}, instances=("main", "anime")
    )
    assert output.model_dump()["instance"] == "anime"
    with pytest.raises(ToolError, match="no enabled sonarr instance named 'other'"):
        await call(SONARR, "sonarr_status", answers, {"instance": "other"})
    with pytest.raises(ToolError, match=r"no enabled sonarr instance$"):
        await call(SONARR, "sonarr_status", answers, instances=())


async def test_an_answer_that_is_not_json_or_not_the_shape_is_a_tool_error() -> None:
    with pytest.raises(ToolError, match="not JSON"):
        await call(SONARR, "sonarr_queue", {"/api/v3/queue": b"<html>login</html>"})
    # Nested past the parser's recursion limit: still "not JSON", not an internal error (#163).
    with pytest.raises(ToolError, match="not JSON"):
        await call(SONARR, "sonarr_queue", {"/api/v3/queue": b"[" * 100_000})
    with pytest.raises(ToolError, match="expected shape"):
        await call(SONARR, "sonarr_queue", {"/api/v3/queue": [1, 2]})
    with pytest.raises(ToolError, match="expected shape"):
        await call(SONARR, "sonarr_calendar", {"/api/v3/calendar": {"records": []}})


async def test_odd_values_are_dropped_not_passed_through() -> None:
    odd = {
        "totalRecords": "many",
        "records": [
            {
                "title": 5,
                "status": "<script>",
                "size": "big",
                "sizeleft": float("nan"),
                "added": "yesterday",
                "series": "not an object",
                "episode": {"seasonNumber": True},
            },
            "not a record",
        ],
    }
    # NaN is not JSON, but a lenient server could send it; Python's parser accepts it.
    output, _ = await call(SONARR, "sonarr_queue", {"/api/v3/queue": json.dumps(odd).encode()})
    data = output.model_dump()
    assert data["total"] == 1
    [item] = data["items"]
    for key in ("release", "status", "size_bytes", "left_bytes", "added"):
        assert item[key] is None, key
    assert item["item"]["series"] is None
    assert item["item"]["season"] is None


async def test_the_probe_reads_only_the_status() -> None:
    from mcparr.outbound.client import ServiceClient

    sent: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json=STATUS)

    client = ServiceClient("main", BASE, REQUESTS, transport=httpx.MockTransport(handle))
    assert SONARR.probe is not None
    probe = await SONARR.probe(client)
    await client.aclose()
    assert probe.version == "4.0.20.3014"
    assert [r.url.path for r in sent] == ["/api/v3/system/status"]


async def test_every_text_field_is_redacted_before_it_is_fenced() -> None:
    leaky = "see user@example.com at 192.0.2.77 or http://203.0.113.5/x?apikey=fake-api-key-5555"
    series = {**SERIES, "title": leaky, "network": leaky}
    record = {
        **QUEUE["records"][0],
        "title": leaky,
        "downloadClient": leaky,
        "indexer": leaky,
        "series": series,
        "episode": {**EPISODE, "title": leaky},
    }
    history = {**HISTORY, "records": [{**HISTORY["records"][0], "sourceTitle": leaky}]}
    outputs = [
        (await call(SONARR, "sonarr_queue", {"/api/v3/queue": {"records": [record]}}))[0],
        (await call(SONARR, "sonarr_history", {"/api/v3/history": history}))[0],
        (await call(SONARR, "sonarr_item", {"/api/v3/series/7": series}, {"id": 7}))[0],
    ]
    for output in outputs:
        body = dumped(output)
        for leaked in ("user@example.com", "192.0.2.77", "203.0.113.5", "fake-api-key-5555"):
            assert leaked not in body
        assert "<<untrusted:sonarr." in body


UNKNOWN_DOWNLOAD = {
    "title": "Some.Other.Show.S01E01.720p.HDTV",
    "status": "completed",
    "trackedDownloadStatus": "warning",
    "trackedDownloadState": "importBlocked",
    "protocol": "torrent",
    "downloadClient": "qBittorrent",
    "downloadId": "FEDCBA9876543210FEDCBA9876543210FEDCBA98",
    "outputPath": "/downloads/complete/Some.Other.Show",
    "statusMessages": [
        {
            "title": "Some.Other.Show.S01E01.720p.HDTV",
            "messages": ["Download wasn't grabbed by Sonarr and not in a category, Skipping"],
        }
    ],
}


async def test_downloads_the_app_does_not_recognize_are_listed_and_marked() -> None:
    whole = {"totalRecords": 2, "records": [QUEUE["records"][0], UNKNOWN_DOWNLOAD]}
    output, context = await call(SONARR, "sonarr_queue", {"/api/v3/queue": whole})
    [request] = context.sent
    assert request.url.params["includeUnknownSeriesItems"] == "true"
    data = output.model_dump()
    assert [i["unknown"] for i in data["items"]] == [False, True]
    assert (data["total"], data["known_total"], data["unknown_total"]) == (2, 1, 1)
    unknown = data["items"][1]
    assert unknown["messages"] == [
        "<<untrusted:sonarr.queue.message>>Download wasn't grabbed by Sonarr and not in a "
        "category, Skipping<</>>"
    ]
    assert unknown["tracked_state"] == "importBlocked"
    lines = output.text().splitlines()
    assert lines[0] == ("sonarr main: 2 of 2 queued (1 known to Sonarr, 1 not recognized by it)")
    assert lines[1].startswith("importPending: <<untrusted:sonarr.series.title>>Example Show")
    assert lines[2].startswith("importBlocked: not recognized by Sonarr: <<untrusted:sonarr.queue")
    body = dumped(output)
    for leaked in ("FEDCBA98", "/downloads/complete/Some.Other.Show"):
        assert leaked not in body


async def test_a_queue_with_none_of_them_says_nothing_of_them() -> None:
    whole = {"totalRecords": 1, "records": [QUEUE["records"][0]]}
    output, context = await call(SONARR, "sonarr_queue", {"/api/v3/queue": whole})
    assert len(context.sent) == 1
    data = output.model_dump()
    assert (data["known_total"], data["unknown_total"]) == (1, 0)
    assert output.text().splitlines()[0] == "sonarr main: 1 of 1 queued"


async def test_the_flag_that_lists_them_is_a_read_of_the_queue_and_nothing_else() -> None:
    rule = next(r for r in REQUESTS.rules if r.name == "queue")
    assert (rule.method, rule.path) == ("GET", "/api/v3/queue")
    assert rule.free_query == {"pageSize", "includeUnknownSeriesItems", "seriesIds"}
    base = BASE + "/api/v3/queue?page=1&includeSeries=true&includeEpisode=true"
    REQUESTS.match(httpx.Request("GET", base + "&includeUnknownSeriesItems=true"))
    for refused in (
        httpx.Request("POST", base),
        httpx.Request("DELETE", BASE + "/api/v3/queue/1?removeFromClient=false"),
        httpx.Request("GET", base + "&blocklist=true"),
        httpx.Request("GET", BASE + "/api/v3/queue/details"),
    ):
        with pytest.raises(RequestNotAllowed):
            REQUESTS.match(refused)


def _paged(records: list[dict[str, Any]]) -> Any:
    """A list as Sonarr pages it: by ``page`` and ``pageSize``, with the total of all of it."""

    def answer(request: httpx.Request) -> httpx.Response:
        page, size = int(request.url.params["page"]), int(request.url.params["pageSize"])
        chunk = records[(page - 1) * size : page * size]
        return httpx.Response(
            200,
            json={
                "sortKey": "date",
                "sortDirection": "descending",
                "totalRecords": len(records),
                "records": chunk,
            },
        )

    return answer


def _episodes(count: int) -> list[dict[str, Any]]:
    return [
        {**EPISODE, "id": n, "seriesId": 7 if n % 3 else 8, "episodeNumber": n}
        for n in range(count)
    ]


async def test_an_existing_call_gives_the_answer_it_gave_with_no_new_field() -> None:
    for name, path in (("sonarr_history", "history"), ("sonarr_missing", "wanted/missing")):
        output, context = await call(SONARR, name, {f"/api/v3/{path}": _paged(_episodes(3))})
        data = output.model_dump(exclude_none=False)
        assert "offset" not in data
        assert "offset" not in json.loads(dumped(output))
        assert dict(context.sent[0].url.params)["page"] == "1"
        assert (data["total"], data["returned"], data["truncated"]) == (3, 3, False)


async def test_missing_pages_by_offset_with_the_total_and_no_gap() -> None:
    answers = {"/api/v3/wanted/missing": _paged(_episodes(25))}
    seen: list[int] = []
    for offset in (0, 10, 20):
        output, _ = await call(SONARR, "sonarr_missing", answers, {"limit": 10, "offset": offset})
        data = output.model_dump()
        assert data["total"] == 25
        seen += [m["item"]["episode"] for m in data["items"]]
        assert data["truncated"] is (offset + data["returned"] < 25)
        assert data.get("offset", 0) == offset
    assert seen == list(range(25))
    output, _ = await call(SONARR, "sonarr_missing", answers, {"limit": 10, "offset": 10})
    assert (
        output.text().splitlines()[0] == "sonarr main: 10 of 25 missing episodes (items 11 to 20)"
    )


async def test_an_offset_between_two_pages_reads_both_and_keeps_the_order() -> None:
    output, context = await call(
        SONARR,
        "sonarr_missing",
        {"/api/v3/wanted/missing": _paged(_episodes(25))},
        {"limit": 10, "offset": 15},
    )
    assert [(r.url.params["page"], r.url.params["pageSize"]) for r in context.sent] == [
        ("2", "10"),
        ("3", "10"),
    ]
    assert [m["item"]["episode"] for m in output.model_dump()["items"]] == list(range(15, 25))


async def test_an_offset_past_the_end_gives_no_items_and_the_total() -> None:
    output, _ = await call(
        SONARR, "sonarr_missing", {"/api/v3/wanted/missing": _paged(_episodes(5))}, {"offset": 50}
    )
    data = output.model_dump()
    assert (data["total"], data["returned"], data["truncated"], data["items"]) == (5, 0, False, [])


async def test_missing_is_filtered_by_series_id_or_title_over_every_page() -> None:
    other = {**SERIES, "id": 8, "title": "Éxample Other", "sortTitle": "example other"}
    records = [
        {**EPISODE, "id": n, "seriesId": 7 if n % 3 else 8, "series": SERIES if n % 3 else other}
        for n in range(1, 1_201)
    ]
    answers = {"/api/v3/wanted/missing": _paged(records)}
    output, context = await call(
        SONARR, "sonarr_missing", answers, {"series_id": 8, "limit": 5, "offset": 2}
    )
    data = output.model_dump()
    assert (data["total"], data["returned"], data["truncated"]) == (400, 5, True)
    assert {r.url.params["pageSize"] for r in context.sent} == {"500"}
    assert [r.url.params["page"] for r in context.sent] == ["1", "2", "3"]
    by_title, _ = await call(SONARR, "sonarr_missing", answers, {"title": "EXAMPLE OTHER"})
    assert by_title.model_dump()["total"] == 400
    both, _ = await call(
        SONARR, "sonarr_missing", answers, {"title": "example", "series_id": 8, "limit": 1}
    )
    assert both.model_dump()["total"] == 400
    none, _ = await call(SONARR, "sonarr_missing", answers, {"title": "nothing like it"})
    assert none.model_dump()["total"] == 0


async def test_a_title_of_only_marks_and_a_bad_id_are_refused() -> None:
    answers = {"/api/v3/wanted/missing": _paged(_episodes(2))}
    with pytest.raises(BadArguments, match="title: give at least one letter") as caught:
        await call(SONARR, "sonarr_missing", answers, {"title": " "})
    assert reasons.of(caught.value) == "bad arguments"
    for bad in ({"series_id": 0}, {"offset": -1}, {"offset": 1_000_001}, {"title": ""}):
        with pytest.raises(ValidationError):
            tool(SONARR, "sonarr_missing").input_model.model_validate_json(json.dumps(bad))


async def test_history_pages_by_offset_newest_first() -> None:
    events = [{**HISTORY["records"][0], "id": n} for n in range(30)]
    answers = {"/api/v3/history": _paged(events)}
    output, context = await call(
        SONARR, "sonarr_history", answers, {"limit": 10, "offset": 20, "event": "grabbed"}
    )
    [sent] = context.sent
    assert (sent.url.params["page"], sent.url.params["sortDirection"]) == ("3", "descending")
    assert sent.url.params["eventType"] == "1"
    data = output.model_dump()
    assert (data["total"], data["returned"], data["truncated"], data["offset"]) == (
        30,
        10,
        False,
        20,
    )


DISKSPACE = [
    {"path": "/tv", "label": "", "freeSpace": 4_000_000_000_000, "totalSpace": 10_000_000_000_000},
    {"path": "/", "label": "root", "freeSpace": 20_000_000_000, "totalSpace": 100_000_000_000},
    {"path": "/odd", "label": "", "freeSpace": 5, "totalSpace": 0},
]
ROOTFOLDERS = [
    {
        "id": 1,
        "path": "/tv/shows",
        "accessible": True,
        "freeSpace": 4_000_000_000_000,
        "totalSpace": 10_000_000_000_000,
        "unmappedFolders": [{"name": "Secret Folder", "path": "/tv/shows/Secret Folder"}],
    },
    {"id": 2, "path": "/gone/tv", "accessible": False, "freeSpace": None},
]


async def test_two_disks_are_told_apart_when_paths_are_hidden() -> None:
    from mcparr.masking_policy import MaskPolicy
    from mcparr.masking_policy import ValueKind as V
    from mcparr.safety import shown

    offered = frozenset({V.ADDRESS, V.EMAIL, V.USER_NAME, V.FILE_PATH, V.TRACKER_NAME})
    policy = MaskPolicy({"sonarr": offered - {V.FILE_PATH}}, {"sonarr": offered})
    disks = [
        {"path": "/mnt/media/tv", "freeSpace": 1, "totalSpace": 10},
        {"path": "/mnt/other/stuff", "freeSpace": 5, "totalSpace": 10},
    ]
    answers = {"/api/v3/diskspace": disks, "/api/v3/rootfolder": []}
    with shown.calling(policy, "sonarr"):
        output, _ = await call(SONARR, "sonarr_storage", answers)
    body = dumped(output)
    assert "/mnt/" not in body
    assert "media" not in body
    assert [(d["disk"], d["percent_used"]) for d in output.model_dump()["disks"]] == [
        (1, 90.0),
        (2, 50.0),
    ]
    assert "disk 1" in output.text()
    assert "disk 2" in output.text()


async def test_the_storage_requests_are_reads_of_the_two_routes() -> None:
    for name in ("diskspace", "rootfolder"):
        rule = next(r for r in REQUESTS.rules if r.name == name)
        assert (rule.method, rule.free_query, rule.fixed_query) == ("GET", frozenset(), {})
    for refused in (
        httpx.Request("POST", BASE + "/api/v3/rootfolder"),
        httpx.Request("DELETE", BASE + "/api/v3/rootfolder/1"),
        httpx.Request("GET", BASE + "/api/v3/rootfolder/1"),
        httpx.Request("GET", BASE + "/api/v3/filesystem?path=/"),
        httpx.Request("GET", BASE + "/api/v3/diskspace?x=1"),
    ):
        with pytest.raises(RequestNotAllowed):
            REQUESTS.match(refused)


async def test_storage_text_is_masked_like_any_text_from_outside() -> None:
    leaky = "share on 192.0.2.77 for user@example.com http://203.0.113.5/x?apikey=fake-api-key-5555"
    answers = {
        "/api/v3/diskspace": [{"path": "/mnt", "label": leaky, "freeSpace": 1, "totalSpace": 2}],
        "/api/v3/rootfolder": [{"id": 1, "path": "/mnt/" + leaky, "accessible": True}],
    }
    output, _ = await call(SONARR, "sonarr_storage", answers)
    body = dumped(output)
    for leaked in ("192.0.2.77", "user@example.com", "fake-api-key-5555"):
        assert leaked not in body
    assert "<<untrusted:sonarr.disk.label>>" in body


async def test_the_queue_is_one_request_and_its_counts_are_of_the_rows_it_read() -> None:
    rows = [UNKNOWN_DOWNLOAD, QUEUE["records"][0], UNKNOWN_DOWNLOAD, UNKNOWN_DOWNLOAD]
    whole = {"totalRecords": 4, "records": rows}
    output, context = await call(SONARR, "sonarr_queue", {"/api/v3/queue": whole}, {"limit": 2})
    assert len(context.sent) == 1
    data = output.model_dump()
    assert [i["unknown"] for i in data["items"]] == [True, False]
    # Counted over the four rows read, not the two shown, and they agree with the total.
    assert (data["total"], data["known_total"], data["unknown_total"]) == (4, 1, 3)
    assert data["truncated"] is True


async def test_a_queue_of_more_rows_than_one_request_reads_does_not_claim_a_count() -> None:
    whole = {"totalRecords": 501, "records": [UNKNOWN_DOWNLOAD] * 500}
    output, context = await call(SONARR, "sonarr_queue", {"/api/v3/queue": whole}, {"limit": 5})
    assert len(context.sent) == 1
    data = output.model_dump()
    assert (data["total"], data["known_total"], data["unknown_total"]) == (501, None, None)
    assert "not counted: more than 500 rows are queued" in output.text()


async def test_an_unknown_row_with_no_title_still_reads_as_one() -> None:
    row = {"status": "completed", "trackedDownloadState": "importBlocked"}
    output, _ = await call(
        SONARR, "sonarr_queue", {"/api/v3/queue": {"totalRecords": 1, "records": [row]}}
    )
    assert output.model_dump()["items"][0]["unknown"] is True
    assert "not recognized by Sonarr: (no title)" in output.text()


def test_the_queue_description_says_a_row_is_an_episode() -> None:
    assert "season pack gives a row for each episode" in tool(SONARR, "sonarr_queue").description


def _history_rows(count: int, series_id: int = 7) -> list[dict[str, Any]]:
    """Rows newest first, a day apart (the 20th down), ids 1000 down."""
    return [
        {
            **HISTORY["records"][0],
            "id": 1000 - n,
            "seriesId": series_id,
            "date": f"2026-12-{20 - n:02d}T07:00:00Z",
        }
        for n in range(count)
    ]


async def test_history_for_a_series_is_one_page_of_the_paged_list() -> None:
    answers = {"/api/v3/history": _paged(_history_rows(30))}
    output, context = await call(
        SONARR, "sonarr_history", answers, {"series_id": 7, "event": "grabbed", "limit": 10}
    )
    [sent] = context.sent
    assert dict(sent.url.params) == {
        "page": "1",
        "pageSize": "10",
        "includeSeries": "true",
        "includeEpisode": "true",
        "sortKey": "date",
        "sortDirection": "descending",
        "eventType": "1",
        "seriesIds": "7",
    }
    data = output.model_dump()
    assert (data["total"], data["returned"], data["truncated"]) == (30, 10, True)


async def test_since_drops_older_rows_and_the_total_is_exact_when_the_page_reached_one() -> None:
    answers = {"/api/v3/history": _paged(_history_rows(15))}
    output, context = await call(
        SONARR, "sonarr_history", answers, {"since": "2026-12-16", "limit": 10}
    )
    assert len(context.sent) == 1
    data = output.model_dump()
    assert [i["date"][:10] for i in data["items"]] == [f"2026-12-{d}" for d in (20, 19, 18, 17, 16)]
    assert (data["total"], data["truncated"]) == (5, False)
    # A page past every match counts nothing: the rows before it were not read, so no total.
    later, _ = await call(
        SONARR, "sonarr_history", answers, {"since": "2026-12-16", "limit": 5, "offset": 10}
    )
    assert (later.model_dump()["total"], later.model_dump()["items"]) == (None, [])
    assert "nothing at offset 10" in later.text()


async def test_since_with_a_full_page_of_newer_rows_does_not_count() -> None:
    answers = {"/api/v3/history": _paged(_history_rows(15))}
    output, _ = await call(SONARR, "sonarr_history", answers, {"since": "2026-12-01", "limit": 5})
    data = output.model_dump()
    assert (data["total"], data["returned"], data["truncated"]) == (None, 5, True)
    assert "5 of more than 5 history events" in output.text()
    whole, _ = await call(SONARR, "sonarr_history", answers, {"since": "2026-12-01", "limit": 50})
    assert (whole.model_dump()["total"], whole.model_dump()["truncated"]) == (15, False)


async def test_an_app_that_ignores_the_series_filter_is_named_and_not_believed() -> None:
    answers = {"/api/v3/history": _paged([*_history_rows(2), *_history_rows(1, series_id=9)])}
    with pytest.raises(
        UnexpectedAnswer, match=r"Sonarr 4\.0 and later can filter its history by series"
    ) as caught:
        await call(SONARR, "sonarr_history", answers, {"series_id": 7})
    assert reasons.of(caught.value) == "unexpected answer"
    # With no id asked for, rows of any series are as expected.
    output, _ = await call(SONARR, "sonarr_history", answers)
    assert output.model_dump()["total"] == 3


DISKSPACE = [
    {"path": "/", "label": "", "freeSpace": 50_000_000_000, "totalSpace": 100_000_000_000},
    {"path": "/config", "label": "", "freeSpace": 50_000_000_000, "totalSpace": 100_000_000_000},
    {"path": "/tv", "label": "", "freeSpace": 4_000_000_000_000, "totalSpace": 10_000_000_000_000},
    {"path": "/tv2", "label": "", "freeSpace": 1, "totalSpace": 0},
    {"path": "/odd", "label": "", "freeSpace": 5, "totalSpace": 2},
]
ROOTFOLDERS = [
    {
        "id": 1,
        "path": "/tv/shows",
        "accessible": True,
        "freeSpace": 4_000_000_000_000,
        "unmappedFolders": [{"name": "Secret Folder", "path": "/tv/shows/Secret Folder"}],
    },
    {"id": 2, "path": "/tv2/more", "accessible": False, "freeSpace": None},
]


async def test_storage_reads_the_two_routes_and_nothing_else() -> None:
    answers = {"/api/v3/diskspace": DISKSPACE, "/api/v3/rootfolder": ROOTFOLDERS}
    output, context = await call(SONARR, "sonarr_storage", answers)
    assert sorted((r.method, r.url.path) for r in context.sent) == [
        ("GET", "/api/v3/diskspace"),
        ("GET", "/api/v3/rootfolder"),
    ]
    assert "Secret Folder" not in dumped(output)


async def test_mounts_of_one_file_system_are_one_disk_and_the_media_disk_leads() -> None:
    answers = {"/api/v3/diskspace": DISKSPACE, "/api/v3/rootfolder": ROOTFOLDERS}
    output, _ = await call(SONARR, "sonarr_storage", answers)
    disks = output.model_dump()["disks"]
    # "/" and "/config" are one file system; the one that holds /tv/shows leads although the
    # system disk is fuller; a size of 0 and free space past the size give no percent.
    assert [(d["disk"], d["mounts"], d["holds_root_folder"]) for d in disks] == [
        (2, 1, True),
        (1, 2, False),
        (4, 1, False),
        (3, 1, False),
    ]
    assert [d["percent_used"] for d in disks] == [60.0, 50.0, 0.0, None]
    assert (disks[0]["size"], disks[0]["used"], disks[0]["free"]) == (
        "9.1 TiB",
        "5.5 TiB",
        "3.6 TiB",
    )
    assert len(disks[1]["paths"]) == 2
    # Free space past the size reads as nothing used, never a negative figure.
    assert disks[2]["used_bytes"] == 0.0
    assert disks[3]["size_bytes"] == 0.0
    lines = output.text().splitlines()
    assert lines[0].startswith(
        "main: root folder 2: not accessible, or no answer in time; "
        "root folder 1 has 3.6 TiB free, on disk 2 (60.0% used of 9.1 TiB)"
    )
    assert any("2 folders on one file system" in line for line in lines)


async def test_a_root_folder_is_on_the_longest_mount_at_a_separator_and_never_on_a_near_name() -> (
    None
):
    answers = {"/api/v3/diskspace": DISKSPACE, "/api/v3/rootfolder": ROOTFOLDERS}
    output, _ = await call(SONARR, "sonarr_storage", answers)
    by_id = {r["id"]: r for r in output.model_dump()["root_folders"]}
    first, second = by_id[1], by_id[2]
    # /tv/shows is on /tv (disk 2), and not on "/". /tv2/more is not on /tv (a near name), and
    # with no free space to compare it is on no disk.
    assert (first["id"], first["disk"]) == (1, 2)
    assert (second["id"], second["disk"], second["accessible"]) == (2, None, False)
    assert "size_bytes" not in first
    assert "not accessible, or no answer in time" in output.text()


async def test_a_root_folder_on_slash_alone_with_other_free_space_is_on_no_disk() -> None:
    answers = {
        "/api/v3/diskspace": DISKSPACE[:1],
        "/api/v3/rootfolder": [{"id": 1, "path": "/media/tv", "accessible": True, "freeSpace": 7}],
    }
    output, _ = await call(SONARR, "sonarr_storage", answers)
    assert output.model_dump()["root_folders"][0]["disk"] is None
    same = {
        "/api/v3/diskspace": DISKSPACE[:1],
        "/api/v3/rootfolder": [
            {"id": 1, "path": "/media/tv", "accessible": True, "freeSpace": 50_000_000_000}
        ],
    }
    output, _ = await call(SONARR, "sonarr_storage", same)
    assert output.model_dump()["root_folders"][0]["disk"] == 1


async def test_the_case_of_a_path_matters() -> None:
    answers = {
        "/api/v3/diskspace": [
            {"path": "/Data", "freeSpace": 1, "totalSpace": 10},
            {"path": "/", "freeSpace": 5, "totalSpace": 10},
        ],
        "/api/v3/rootfolder": [{"id": 1, "path": "/data/tv", "accessible": True, "freeSpace": 1}],
    }
    output, _ = await call(SONARR, "sonarr_storage", answers)
    assert output.model_dump()["root_folders"][0]["disk"] is None


async def test_the_media_on_a_share_that_is_90_percent_full_is_what_sonarr_can_say_of_it() -> None:
    # Sonarr lists fixed drives only (DiskSpaceService.cs): the share is not in its list, and its
    # root folder has only a free space. The system disk is not the headline.
    answers = {
        "/api/v3/diskspace": [
            {"path": "/", "label": "", "freeSpace": 90_000_000_000, "totalSpace": 100_000_000_000},
        ],
        "/api/v3/rootfolder": [
            {"id": 1, "path": "/share/tv", "accessible": True, "freeSpace": 1_000_000_000_000},
        ],
    }
    output, _ = await call(SONARR, "sonarr_storage", answers)
    lines = output.text().splitlines()
    assert "1 has 931.3 GiB free" in lines[0]
    assert "size is not known" in lines[0]
    assert "another arr's storage tool" in lines[1]
    assert "10.0% used" not in lines[0]
    assert "fixed drives only" in tool(SONARR, "sonarr_storage").description


async def test_the_fullest_disk_leads_when_there_is_no_root_folder() -> None:
    answers = {"/api/v3/diskspace": DISKSPACE[:3], "/api/v3/rootfolder": []}
    output, _ = await call(SONARR, "sonarr_storage", answers)
    assert output.text().splitlines()[0] == (
        "main: no root folder is listed; the disk that holds the media is not known; "
        "the fullest disk is 60.0% used (disk 2)"
    )


async def test_the_lists_of_disks_and_root_folders_are_cut_and_say_so() -> None:
    disks = [{"path": f"/m{n}", "freeSpace": n, "totalSpace": 1000} for n in range(70)]
    folders = [{"id": n, "path": f"/m{n}/x", "accessible": True, "freeSpace": n} for n in range(70)]
    answers = {"/api/v3/diskspace": disks, "/api/v3/rootfolder": folders}
    output, _ = await call(SONARR, "sonarr_storage", answers)
    data = output.model_dump()
    assert (len(data["disks"]), len(data["root_folders"]), data["truncated"]) == (64, 64, True)
    assert "Only the first 64 of each list are shown." in output.text()


@pytest.mark.parametrize(
    ("size", "free", "percent"),
    [(3, 1, 66.7), (1000, 1, 99.9), (1000, 999, 0.1), (7, 0, 100.0), (100, 100, 0.0)],
)
async def test_percent_used_is_rounded_to_a_tenth(size: int, free: int, percent: float) -> None:
    answers = {
        "/api/v3/diskspace": [{"path": "/x", "freeSpace": free, "totalSpace": size}],
        "/api/v3/rootfolder": [],
    }
    output, _ = await call(SONARR, "sonarr_storage", answers)
    assert output.model_dump()["disks"][0]["percent_used"] == percent


async def test_a_history_that_came_sorted_by_something_else_is_refused() -> None:
    swapped = {**HISTORY, "sortKey": "movieMetadata.sortTitle"}
    with pytest.raises(UnexpectedAnswer, match="did not come sorted by date, descending") as caught:
        await call(SONARR, "sonarr_history", {"/api/v3/history": swapped}, {"since": "2026-12-01"})
    assert reasons.of(caught.value) == "unexpected answer"


async def test_an_empty_missing_list_says_it_may_be_a_filter_or_nothing_missing() -> None:
    answers = {"/api/v3/wanted/missing": _paged([])}
    output, _ = await call(SONARR, "sonarr_missing", answers, {})
    assert "0 of 0" in output.text().splitlines()[0]
    assert "(none match, or nothing is missing)" in output.text().splitlines()[0]
    filtered, _ = await call(SONARR, "sonarr_missing", answers, {"title": "nothing like it"})
    assert "(none match, or nothing is missing)" in filtered.text().splitlines()[0]


async def test_a_root_folder_with_no_free_space_is_never_put_on_the_system_disk() -> None:
    # Overlay at 50%, the media share not accessible: the first line must not read as if the
    # overlay held the media.
    answers = {
        "/api/v3/diskspace": [{"path": "/", "freeSpace": 50, "totalSpace": 100}],
        "/api/v3/rootfolder": [{"id": 1, "path": "/tv", "accessible": False, "freeSpace": None}],
    }
    output, _ = await call(SONARR, "sonarr_storage", answers)
    data = output.model_dump()
    assert data["root_folders"][0]["disk"] is None
    assert data["disks"][0]["holds_root_folder"] is False
    first = output.text().splitlines()[0]
    assert first.startswith("main: root folder 1: not accessible, or no answer in time; ")
    assert first.index("not accessible") < first.index("50.0%")
    assert "which holds the media" not in first


async def test_root_folders_beyond_the_limit_are_cut_and_say_so_with_few_disks() -> None:
    folders = [{"id": n, "path": f"/tv/{n}", "accessible": True, "freeSpace": 5} for n in range(65)]
    answers = {
        "/api/v3/diskspace": [{"path": "/tv", "freeSpace": 5, "totalSpace": 100}],
        "/api/v3/rootfolder": folders,
    }
    output, _ = await call(SONARR, "sonarr_storage", answers)
    data = output.model_dump()
    assert (len(data["disks"]), len(data["root_folders"]), data["truncated"]) == (1, 64, True)


async def test_a_root_folder_beside_a_longer_name_is_not_inside_it() -> None:
    answers = {
        "/api/v3/diskspace": [
            {"path": "/tv", "freeSpace": 10, "totalSpace": 100},
            {"path": "/tv2", "freeSpace": 90, "totalSpace": 100},
        ],
        "/api/v3/rootfolder": [
            {"id": 1, "path": "/tv2/shows", "accessible": True, "freeSpace": 90}
        ],
    }
    output, _ = await call(SONARR, "sonarr_storage", answers)
    data = output.model_dump()
    on = {
        d["paths"][0].replace("<</>>", "").split(">>")[-1]: d["holds_root_folder"]
        for d in data["disks"]
    }
    assert on == {"/tv": False, "/tv2": True}
    # A path that only starts with the mount's name is not inside it.
    answers["/api/v3/rootfolder"] = [{"id": 1, "path": "/tv2", "accessible": True, "freeSpace": 90}]
    answers["/api/v3/diskspace"] = answers["/api/v3/diskspace"][:1]
    output, _ = await call(SONARR, "sonarr_storage", answers)
    assert output.model_dump()["root_folders"][0]["disk"] is None


GB = 10**9


async def _first_line(disks: list[dict[str, Any]], folders: list[dict[str, Any]]) -> str:
    answers = {"/api/v3/diskspace": disks, "/api/v3/rootfolder": folders}
    output, _ = await call(SONARR, "sonarr_storage", answers)
    return output.text().splitlines()[0]


def _root(number: int, path: str, free: int | None, accessible: bool = True) -> dict[str, Any]:
    return {"id": number, "path": path, "accessible": accessible, "freeSpace": free}


@pytest.mark.parametrize(
    ("mount", "mount_free", "folder", "folder_free", "accessible", "on_disk", "says"),
    [
        # path and free space both match: the disk's figures are added
        ("/data", 80 * GB, "/data/tv", 80 * GB, True, True, "on disk 1 (20.0% used of 93.1 GiB)"),
        # within 0.1% of the disk's size: a download between the two reads
        ("/data", 80 * GB, "/data/tv", 80 * GB - GB // 20, True, True, "on disk 1"),
        ("/data", 80 * GB, "/data/tv", 80 * GB - GB // 2, True, False, "its size is not known"),
        # the path matches and the free space differs: a share the app does not list
        (
            "/data",
            80 * GB,
            "/data/tv",
            0,
            True,
            False,
            "root folder 1 has 0 B free, its size is not",
        ),
        ("/data", 80 * GB, "/data/tv", 70 * GB, True, False, "its size is not known"),
        # the same on "/"
        ("/", 80 * GB, "/tv", 0, True, False, "root folder 1 has 0 B free, its size"),
        # no free space, or not accessible: nothing to compare
        ("/data", 80 * GB, "/data/tv", None, True, False, "no free space reported"),
        ("/data", 80 * GB, "/data/tv", None, False, False, "not accessible, or no answer"),
        ("/", 80 * GB, "/tv", None, False, False, "not accessible, or no answer"),
    ],
)
async def test_a_disk_is_trusted_only_when_path_and_free_space_both_match(
    mount: str,
    mount_free: int,
    folder: str,
    folder_free: int | None,
    accessible: bool,
    on_disk: bool,
    says: str,
) -> None:
    disks = [{"path": mount, "freeSpace": mount_free, "totalSpace": 100 * GB}]
    answers = {
        "/api/v3/diskspace": disks,
        "/api/v3/rootfolder": [_root(1, folder, folder_free, accessible)],
    }
    output, _ = await call(SONARR, "sonarr_storage", answers)
    data = output.model_dump()
    first = output.text().splitlines()[0]
    assert (data["root_folders"][0]["disk"] == 1) is on_disk
    assert data["disks"][0]["holds_root_folder"] is on_disk
    assert says in first
    if not on_disk:
        assert "20.0% used on disk 1, which holds" not in first
        assert "which holds the media" not in first
        assert "(20.0% used" not in first


async def test_the_first_line_names_three_root_folders_the_fullest_among_them_past_the_limit() -> (
    None
):
    disks = [{"path": "/x", "freeSpace": 1, "totalSpace": 100 * GB}]
    folders = [_root(n, f"/media/{n}", 50 * GB + n) for n in range(1, 71)]
    folders.append(_root(99, "/media/last", 0))  # the fullest is the 71st
    first = await _first_line(disks, folders)
    assert first.index("root folder 99 has 0 B free") < first.index("root folder 1 has")
    assert first.count("root folder ") == 3
    assert (
        "and 61 more root folders, with more free space; and 7 more root folders not shown" in first
    )
    answers = {"/api/v3/diskspace": disks, "/api/v3/rootfolder": folders}
    output, _ = await call(SONARR, "sonarr_storage", answers)
    data = output.model_dump()
    assert (len(data["root_folders"]), data["truncated"]) == (64, True)
    assert data["root_folders"][0]["id"] == 99


async def test_a_folder_without_an_answer_comes_before_the_fullest_one() -> None:
    folders = [_root(1, "/a", 5 * GB), _root(2, "/b", 0), _root(3, "/c", None, False)]
    first = await _first_line([], folders)
    assert first.index("root folder 3: not accessible") < first.index("root folder 2 has 0 B")
    assert first.index("root folder 2 has 0 B") < first.index("root folder 1 has")


async def test_a_history_that_says_how_it_sorts_by_half_is_refused() -> None:
    rows = _history_rows(3)
    half = {"sortKey": "sourceTitle", "totalRecords": 3, "records": rows}
    with pytest.raises(UnexpectedAnswer):
        await call(SONARR, "sonarr_history", {"/api/v3/history": half}, {})


async def test_a_history_with_no_sort_stated_and_dates_that_prove_nothing_says_so() -> None:
    def bare(rows: list[dict[str, Any]]) -> dict[str, Any]:
        return {"totalRecords": len(rows), "records": rows}

    one, _ = await call(SONARR, "sonarr_history", {"/api/v3/history": bare(_history_rows(1))}, {})
    assert one.model_dump()["order_unproven"] is True
    assert "without proof" in one.text()
    many, _ = await call(SONARR, "sonarr_history", {"/api/v3/history": bare(_history_rows(3))}, {})
    assert "order_unproven" not in many.model_dump()
    assert "without proof" not in many.text()


async def test_since_past_the_end_is_not_truncated() -> None:
    answers = {"/api/v3/history": _paged(_history_rows(15))}
    later, _ = await call(
        SONARR, "sonarr_history", answers, {"since": "2026-12-16", "limit": 5, "offset": 10}
    )
    data = later.model_dump()
    assert (data["total"], data["items"], data["truncated"]) == (None, [], False)
    # A page that kept rows and may be followed by more is still truncated.
    wide = {"/api/v3/history": _paged(_history_rows(15))}
    first, _ = await call(SONARR, "sonarr_history", wide, {"since": "2026-01-01", "limit": 5})
    assert (first.model_dump()["total"], first.model_dump()["truncated"]) == (None, True)


async def test_folders_without_an_answer_are_counted_as_such_and_all_five_are_kept() -> None:
    folders = [_root(n, f"/down/{n}", None, False) for n in range(1, 6)]
    folders.append(_root(9, "/ok", 5 * GB))
    first = await _first_line([], folders)
    assert first.count("not accessible, or no answer in time") == 3
    assert "and 2 more with no answer" in first
    assert "root folder 9 has" not in first
    assert "and 1 more root folder, with more free space" in first
    # One folder that answers, below three with no answer: it is counted on its own.
    with_more = await _first_line([], [*folders, _root(10, "/ok2", 6 * GB)])
    assert "and 2 more with no answer; and 2 more root folders, with more free space" in with_more


async def test_one_root_folder_not_shown_is_said_in_the_singular() -> None:
    folders = [_root(n, f"/ok/{n}", n * GB) for n in range(1, 65)]
    folders.append(_root(500, "/late", 999 * GB, False))
    answers = {"/api/v3/diskspace": [], "/api/v3/rootfolder": folders}
    output, _ = await call(SONARR, "sonarr_storage", answers)
    first = output.text().splitlines()[0]
    assert "and 1 more root folder not shown" in first
    assert "and 1 more root folders" not in first


async def test_folders_without_an_answer_are_never_cut_by_the_limit_of_64() -> None:
    folders = [_root(n, f"/ok/{n}", n * GB) for n in range(1, 71)]
    folders.append(_root(500, "/late", 999 * GB, False))  # inaccessible, free space stale
    answers = {"/api/v3/diskspace": [], "/api/v3/rootfolder": folders}
    output, _ = await call(SONARR, "sonarr_storage", answers)
    data = output.model_dump()
    assert [r["id"] for r in data["root_folders"]][:3] == [500, 1, 2]
    assert len(data["root_folders"]) == 64
    assert output.text().splitlines()[0].index("root folder 500: not") < 30
    assert "and 61 more root folders, with more free space" in output.text().splitlines()[0]
    assert "and 7 more root folders not shown" in output.text().splitlines()[0]


async def test_a_title_that_matches_no_series_does_not_read_as_an_empty_library() -> None:
    output, _ = await call(SONARR, "sonarr_item", {"/api/v3/series": [SERIES]}, {"title": "zzqx"})
    assert output.text() == "sonarr main: no series matches the title"


@pytest.mark.parametrize(
    ("status", "monitored", "said"),
    [
        ("continuing", True, ", continuing"),
        ("ended", False, ", ended, not monitored"),
        ("ended", None, ", ended"),
        (None, False, ", not monitored"),
        (None, None, ""),
    ],
)
async def test_both_series_lines_give_the_status_and_say_only_a_known_not_monitored(
    status: str | None, monitored: bool | None, said: str
) -> None:
    series = {**SERIES, "status": status, "monitored": monitored}
    one, _ = await call(SONARR, "sonarr_item", {"/api/v3/series/7": series}, {"id": 7})
    listed, _ = await call(SONARR, "sonarr_series", {"/api/v3/series": [series]})
    title = one.model_dump()["items"][0]["title"]
    assert one.text().splitlines()[1] == f"7: {title} (2021){said}, 28/30 episodes"
    assert listed.text().splitlines()[1] == (
        f"7: {title} (2021){said}, 28/30 episodes, 0.1 GiB, added 2024-01-02"
    )


@pytest.mark.parametrize(
    ("answers", "arguments"),
    [
        # The read of one series sends zeros; the list sends no statistics at all.
        (
            {
                "/api/v3/series/7": SERIES
                | {"statistics": {"episodeCount": 0, "episodeFileCount": 0}}
            },
            {"id": 7},
        ),
        (
            {"/api/v3/series": [{k: v for k, v in SERIES.items() if k != "statistics"}]},
            {"title": "example"},
        ),
    ],
)
async def test_item_says_0_episodes_for_a_series_that_has_none(
    answers: dict[str, Any], arguments: dict[str, Any]
) -> None:
    output, _ = await call(SONARR, "sonarr_item", answers, arguments)
    assert isinstance(output, Items)
    assert (output.items[0].episodes, output.items[0].episodes_with_files) == (0, 0)
    assert "0/0 episodes" in output.text()


async def test_item_gives_no_count_where_sonarr_gives_none_for_one_series() -> None:
    series = {k: v for k, v in SERIES.items() if k != "statistics"}
    output, _ = await call(SONARR, "sonarr_item", {"/api/v3/series/7": series}, {"id": 7})
    assert isinstance(output, Items)
    assert output.items[0].episodes is None
    assert "episodes" not in output.text()


async def test_item_by_title_keeps_the_counts_sonarr_sends() -> None:
    output, _ = await call(
        SONARR, "sonarr_item", {"/api/v3/series": [SERIES]}, {"title": "example"}
    )
    assert isinstance(output, Items)
    assert (output.items[0].episodes, output.items[0].episodes_with_files) == (30, 28)
    assert "28/30 episodes" in output.text()
