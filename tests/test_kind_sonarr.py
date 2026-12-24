"""Sonarr's request list (R1), its tools' projections (R4, R5) and their arguments (R3)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from kind_harness import FAKE_KEY, call, dumped, tool
from pydantic import ValidationError

from mcparr.kinds import KINDS
from mcparr.kinds.sonarr import REQUESTS, SONARR
from mcparr.outbound.rules import RequestNotAllowed
from mcparr.tools.registry import ToolError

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
        ("GET", "/api/v3/health"),
        ("GET", "/api/v3/queue"),
        ("GET", "/api/v3/history"),
        ("GET", "/api/v3/history/since"),
        ("GET", "/api/v3/history/series"),
        ("GET", "/api/v3/wanted/missing"),
        ("GET", "/api/v3/calendar"),
        ("GET", "/api/v3/diskspace"),
        ("GET", "/api/v3/rootfolder"),
        ("GET", "/api/v3/series"),
        ("GET", "/api/v3/series/{id:int}"),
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
        ("GET", "/api/v3/history/since?date=2026-12-01&includeSeries=false"),
        ("GET", "/api/v3/history/series?seriesId=7&seasonNumber=1"),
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


def _queue_answers(whole: dict[str, Any], recognized: int) -> Any:
    """The queue as Sonarr answers it: the whole of it with ``includeUnknownSeriesItems=true``,
    and only ``recognized`` records' worth of total without."""

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.params["includeUnknownSeriesItems"] == "true":
            return httpx.Response(200, json=whole)
        return httpx.Response(200, json={"totalRecords": recognized, "records": []})

    return answer


async def test_queue_projects_each_download_without_ids_or_paths() -> None:
    output, context = await call(
        SONARR, "sonarr_queue", {"/api/v3/queue": _queue_answers(QUEUE, 2)}, {"limit": 2}
    )
    first_sent = context.sent[0]
    assert dict(first_sent.url.params) == {
        "page": "1",
        "pageSize": "2",
        "includeSeries": "true",
        "includeEpisode": "true",
        "includeUnknownSeriesItems": "true",
    }
    data = output.model_dump()
    assert (data["total"], data["returned"], data["truncated"]) == (3, 2, True)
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
    history = {"totalRecords": 1, "records": [{**HISTORY["records"][0], "sourceTitle": leaky}]}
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


async def test_a_page_short_of_the_queue_asks_for_the_others_alone_to_count_them() -> None:
    whole = {"totalRecords": 7, "records": [UNKNOWN_DOWNLOAD, QUEUE["records"][0]]}
    output, context = await call(
        SONARR, "sonarr_queue", {"/api/v3/queue": _queue_answers(whole, 4)}, {"limit": 2}
    )
    asked = [dict(r.url.params) for r in context.sent]
    assert [(a["pageSize"], a["includeUnknownSeriesItems"]) for a in asked] == [
        ("2", "true"),
        ("1", "false"),
    ]
    data = output.model_dump()
    assert (data["total"], data["returned"], data["truncated"]) == (7, 2, True)
    assert (data["known_total"], data["unknown_total"]) == (4, 3)
    # One unknown among the two shown, three in all.
    assert [i["unknown"] for i in data["items"]] == [True, False]
    assert "3 not recognized by it" in output.text()


async def test_the_flag_that_lists_them_is_a_read_of_the_queue_and_nothing_else() -> None:
    rule = next(r for r in REQUESTS.rules if r.name == "queue")
    assert (rule.method, rule.path) == ("GET", "/api/v3/queue")
    assert rule.free_query == {"pageSize", "includeUnknownSeriesItems"}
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
        return httpx.Response(200, json={"totalRecords": len(records), "records": chunk})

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
    with pytest.raises(ToolError, match="title: give at least one letter"):
        await call(SONARR, "sonarr_missing", answers, {"title": " "})
    for bad in ({"series_id": 0}, {"offset": -1}, {"offset": 10_001}, {"title": ""}):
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


def _dated(count: int, series_id: int = 7) -> list[dict[str, Any]]:
    """History records from the oldest, as ``/history/since`` answers, a day apart."""
    return [
        {
            **HISTORY["records"][0],
            "id": n,
            "seriesId": series_id,
            "date": f"2026-12-{n:02d}T07:00:00Z",
            "sourceTitle": f"Example.Show.S01E{n:02d}",
        }
        for n in range(1, 21)
    ]


async def test_since_reads_the_apps_list_from_a_time_and_pages_it_newest_first() -> None:
    answers = {"/api/v3/history/since": _dated(20)}
    output, context = await call(
        SONARR, "sonarr_history", answers, {"since": "2026-12-05", "limit": 3, "offset": 2}
    )
    [sent] = context.sent
    assert dict(sent.url.params) == {
        "date": "2026-12-05T00:00:00Z",
        "includeSeries": "true",
        "includeEpisode": "true",
    }
    data = output.model_dump()
    assert (data["total"], data["returned"], data["truncated"], data["offset"]) == (16, 3, True, 2)
    assert [i["date"][:10] for i in data["items"]] == ["2026-12-18", "2026-12-17", "2026-12-16"]
    assert data["items"][0]["item"]["series"].endswith("Example Show<</>>")


async def test_since_with_an_event_passes_the_event_number() -> None:
    _, context = await call(
        SONARR,
        "sonarr_history",
        {"/api/v3/history/since": []},
        {"since": "2026-12-05T08:00:00+02:00", "event": "downloadFailed"},
    )
    assert dict(context.sent[0].url.params)["eventType"] == "4"
    assert context.sent[0].url.params["date"] == "2026-12-05T06:00:00Z"


async def test_a_series_id_reads_that_series_and_a_since_cuts_it_in_mcparr() -> None:
    answers = {"/api/v3/history/series": _dated(20)}
    output, context = await call(SONARR, "sonarr_history", answers, {"series_id": 7, "limit": 500})
    [sent] = context.sent
    assert sent.url.path == "/api/v3/history/series"
    assert dict(sent.url.params) == {
        "seriesId": "7",
        "includeSeries": "true",
        "includeEpisode": "true",
    }
    assert output.model_dump()["total"] == 20
    cut, _ = await call(
        SONARR, "sonarr_history", answers, {"series_id": 7, "since": "2026-12-18T12:00:00Z"}
    )
    data = cut.model_dump()
    assert data["total"] == 2
    assert [i["date"][:10] for i in data["items"]] == ["2026-12-20", "2026-12-19"]


async def test_a_streamed_history_never_returns_a_records_data() -> None:
    output, _ = await call(
        SONARR, "sonarr_history", {"/api/v3/history/since": _dated(3)}, {"since": "2026-12-01"}
    )
    body = dumped(output)
    for leaked in ("indexer.example.com", "fake-api-key-2222", "fake-passkey-3333", "ABCDEF01"):
        assert leaked not in body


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


async def test_storage_reads_the_disks_and_root_folders_and_nothing_else() -> None:
    answers = {"/api/v3/diskspace": DISKSPACE, "/api/v3/rootfolder": ROOTFOLDERS}
    output, context = await call(SONARR, "sonarr_storage", answers)
    assert sorted((r.method, r.url.path) for r in context.sent) == [
        ("GET", "/api/v3/diskspace"),
        ("GET", "/api/v3/rootfolder"),
    ]
    data = output.model_dump()
    # The fullest first, each keeping its place in the app's own list; no size is last.
    assert [(d["disk"], d["percent_used"]) for d in data["disks"]] == [
        (2, 80.0),
        (1, 60.0),
        (3, None),
    ]
    tv = data["disks"][1]
    assert (tv["size_bytes"], tv["used_bytes"], tv["free_bytes"]) == (
        10_000_000_000_000,
        6_000_000_000_000,
        4_000_000_000_000,
    )
    assert (tv["size"], tv["used"], tv["free"]) == ("9.1 TiB", "5.5 TiB", "3.6 TiB")
    # A root folder says which disk it is on (the longest path that holds it).
    assert [(r["id"], r["disk"], r["accessible"]) for r in data["root_folders"]] == [
        (1, 1, True),
        (2, 2, False),
    ]
    assert "Secret Folder" not in dumped(output)


async def test_the_text_leads_with_the_fullest_disk_and_warns_against_adding_up() -> None:
    answers = {"/api/v3/diskspace": DISKSPACE, "/api/v3/rootfolder": ROOTFOLDERS}
    output, _ = await call(SONARR, "sonarr_storage", answers)
    lines = output.text().splitlines()
    assert lines[0] == "main: 3 disks, the fullest is 80.0% used (disk 2)"
    assert "do not add them up" in lines[1]
    assert lines[2].startswith("80.0% used: disk 2 <<untrusted:sonarr.disk.path>>/<</>>")
    assert "74.5 GiB used, 18.6 GiB free of 93.1 GiB" in lines[2]
    assert any("root folder 2" in line and "not accessible" in line for line in lines)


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


async def test_odd_storage_values_are_dropped() -> None:
    odd = {
        "/api/v3/diskspace": [{"path": 5, "freeSpace": "x", "totalSpace": float("nan")}, "no"],
        "/api/v3/rootfolder": [{"id": "1", "accessible": "yes"}],
    }
    output, _ = await call(
        SONARR, "sonarr_storage", {k: json.dumps(v).encode() for k, v in odd.items()}
    )
    [disk] = output.model_dump()["disks"]
    assert (disk["path"], disk["size_bytes"], disk["percent_used"]) == (None, None, None)
    [root] = output.model_dump()["root_folders"]
    assert (root["id"], root["accessible"], root["disk"]) == (None, None, None)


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
