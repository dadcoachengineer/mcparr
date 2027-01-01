"""Radarr's request list (R1), its tools' projections (R4, R5) and their arguments (R3)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from kind_harness import FAKE_KEY, call, dumped, tool
from pydantic import ValidationError

from mcparr import reasons
from mcparr.kinds import KINDS
from mcparr.kinds.radarr import RADARR, REQUESTS
from mcparr.outbound.client import ServiceError
from mcparr.outbound.rules import RequestNotAllowed
from mcparr.tools.registry import BadArguments, ToolError, UnexpectedAnswer

pytestmark = pytest.mark.anyio

BASE = "http://192.0.2.10:7878"

STATUS = {
    "appName": "Radarr",
    "version": "5.14.0.9383",
    "branch": "master",
    "startTime": "2026-12-16T08:00:00Z",
    "startupPath": "/app/radarr/bin",
    "appData": "/config",
}
HEALTH = [
    {"source": "DownloadClientCheck", "type": "error", "message": "Unable to reach x@example.com"}
]
MOVIE = {
    "id": 11,
    "title": "Example Film",
    "originalTitle": "Film d'exemple",
    "sortTitle": "example film",
    "alternateTitles": [{"title": "Beispielfilm"}],
    "year": 2019,
    "status": "released",
    "monitored": True,
    "hasFile": False,
    "isAvailable": True,
    "studio": "Example Studio",
    "tmdbId": 4242,
    "imdbId": "tt0000042",
    "inCinemas": "2019-05-01T00:00:00Z",
    "digitalRelease": "2019-08-01T00:00:00Z",
    "sizeOnDisk": 0,
    "path": "/movies/Example Film (2019)",
    "rootFolderPath": "/movies",
    "folderName": "/movies/Example Film (2019)",
    "movieFile": {"path": "/movies/Example Film (2019)/film.mkv", "sceneName": "x"},
    "added": "2024-02-03T04:05:06Z",
    "lastSearchTime": "2026-12-15T00:00:00Z",
}
QUEUE: dict[str, Any] = {
    "totalRecords": 1,
    "records": [
        {
            "title": "Example.Film.2019.2160p.UHD.BluRay",
            "movie": MOVIE,
            "status": "completed",
            "trackedDownloadStatus": "warning",
            "trackedDownloadState": "importBlocked",
            "protocol": "usenet",
            "quality": {"quality": {"name": "Bluray-2160p"}},
            "size": 50000000000,
            "sizeleft": 0,
            "downloadClient": "SABnzbd",
            "indexer": "Example Indexer",
            "downloadId": "SABnzbd_nzo_fakeid0000",
            "outputPath": "/downloads/complete/Example.Film",
            "statusMessages": [{"title": "x", "messages": ["Not an upgrade for existing file"]}],
        }
    ],
}
HISTORY: dict[str, Any] = {
    "sortKey": "date",
    "sortDirection": "descending",
    "totalRecords": 1,
    "records": [
        {
            "date": "2026-12-16T07:00:00Z",
            "eventType": "downloadFailed",
            "sourceTitle": "Example.Film.2019.1080p",
            "movie": MOVIE,
            "quality": {"quality": {"name": "WEBDL-1080p"}},
            "downloadId": "fake-download-id-0000",
            "data": {
                "downloadUrl": "https://tracker.example.com/download/1?passkey=fake-passkey-4444",
                "torrentInfoHash": "0123456789abcdef0123456789abcdef01234567",
                "message": "failed",
            },
        }
    ],
}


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
        ("GET", "/api/v3/movie"),
        ("GET", "/api/v3/movie/{id:int}"),
    }
    assert KINDS["radarr"] is RADARR


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", "/api/v3/movie/lookup?term=example"),  # a TMDB search
        ("GET", "/api/v3/movie/lookup"),
        ("GET", "/api/v3/movie/lookup/tmdb?tmdbId=1"),
        ("GET", "/api/v3/movie/11/folder"),
        ("POST", "/api/v3/command"),
        ("GET", "/api/v3/release?movieId=11"),
        ("POST", "/api/v3/queue/grab/1"),
        ("POST", "/api/v3/history/failed/1"),
        ("GET", "/api/v3/history/since"),
        ("GET", "/api/v3/history/since?date=2026-12-01"),
        ("GET", "/api/v3/history/movie?movieId=11"),
        ("GET", "/api/v3/history?movieIds=11&downloadId=x"),
        ("GET", "/api/v3/wanted/cutoff"),
        ("GET", "/api/v3/calendar?tags=1"),
        ("GET", "/api/v3/movie?tmdbId=1"),
    ],
)
async def test_any_other_request_is_refused(method: str, path: str) -> None:
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(httpx.Request(method, BASE + path))


async def test_status_drops_paths_and_fences_health() -> None:
    output, context = await call(
        RADARR, "radarr_status", {"/api/v3/system/status": STATUS, "/api/v3/health": HEALTH}
    )
    assert {r.headers["X-Api-Key"] for r in context.sent} == {FAKE_KEY}
    body = dumped(output)
    assert "5.14.0.9383" in body
    for leaked in ("/config", "/app/radarr", "x@example.com"):
        assert leaked not in body


async def test_queue_projects_each_download_without_ids_or_paths() -> None:
    output, context = await call(RADARR, "radarr_queue", {"/api/v3/queue": QUEUE}, {"limit": 5})
    assert dict(context.sent[0].url.params) == {
        "page": "1",
        "pageSize": "500",
        "includeMovie": "true",
        "includeUnknownMovieItems": "true",
    }
    [item] = output.model_dump()["items"]
    assert item["unknown"] is False
    assert item["movie"]["year"] == 2019
    assert (item["tracked_state"], item["quality"]) == ("importBlocked", "Bluray-2160p")
    body = dumped(output)
    for leaked in ("fakeid0000", "/downloads", "/movies"):
        assert leaked not in body


async def test_history_maps_radarr_s_own_event_numbers_and_drops_data() -> None:
    expected = {
        "grabbed": "1",
        "downloadFailed": "4",
        "movieFileDeleted": "6",
        "downloadIgnored": "9",
    }
    for event, number in expected.items():
        _, context = await call(
            RADARR, "radarr_history", {"/api/v3/history": HISTORY}, {"event": event}
        )
        assert context.sent[0].url.params["eventType"] == number
    output, _ = await call(RADARR, "radarr_history", {"/api/v3/history": HISTORY})
    [event_item] = output.model_dump()["items"]
    assert event_item["event"] == "downloadFailed"
    body = dumped(output)
    for leaked in ("fake-passkey-4444", "tracker.example.com", "0123456789abcdef", "fake-download"):
        assert leaked not in body


async def test_missing_and_calendar_project_movies() -> None:
    page = {"totalRecords": 40, "records": [MOVIE]}
    output, context = await call(RADARR, "radarr_missing", {"/api/v3/wanted/missing": page})
    assert context.sent[0].url.params["monitored"] == "true"
    data = output.model_dump()
    assert (data["total"], data["returned"], data["truncated"]) == (40, 1, True)
    assert data["items"][0]["digital_release"] == "2019-08-01T00:00:00Z"

    output, context = await call(
        RADARR, "radarr_calendar", {"/api/v3/calendar": [MOVIE, MOVIE]}, {"limit": 1}
    )
    params = context.sent[0].url.params
    assert params["start"] < params["end"]
    data = output.model_dump()
    assert (data["total"], data["returned"], data["truncated"]) == (2, 1, True)
    assert "/movies" not in dumped(output)


def large_library(count: int) -> list[dict[str, Any]]:
    """``count`` movies of about 3.1 KiB of JSON each, the size real Radarr entries run to."""
    return [
        {
            **MOVIE,
            "id": n,
            "title": f"Film {n}",
            "sortTitle": f"film {n}",
            "originalTitle": None,
            "alternateTitles": [],
            "overview": "o" * 2600,
        }
        for n in range(1, count + 1)
    ]


async def test_a_title_is_found_in_a_library_of_ten_thousand_movies() -> None:
    # About 31 MiB of JSON: twice the whole-response limit, read one movie at a time (#99).
    library = large_library(10_000)
    library[-1] = {**library[-1], "title": "Needle", "sortTitle": "needle"}
    body = json.dumps(library).encode()
    assert len(body) > 30 * 1024 * 1024
    output, _ = await call(RADARR, "radarr_item", {"/api/v3/movie": body}, {"title": "needle"})
    found = output.model_dump()
    assert (found["total"], found["truncated"]) == (1, False)
    assert [m["id"] for m in found["items"]] == [10_000]
    output, _ = await call(RADARR, "radarr_item", {"/api/v3/movie": body}, {"title": "film"})
    everything = output.model_dump()
    assert (everything["total"], everything["returned"], everything["truncated"]) == (
        9_999,
        10,
        True,
    )
    assert [m["id"] for m in everything["items"]] == list(range(1, 11))


async def test_a_library_answer_that_is_not_a_list_is_an_error() -> None:
    with pytest.raises(ServiceError, match="answer is not a JSON list"):
        await call(RADARR, "radarr_item", {"/api/v3/movie": {"records": []}}, {"title": "x"})


async def test_item_by_id_and_by_a_title_in_the_library() -> None:
    by_id, context = await call(RADARR, "radarr_item", {"/api/v3/movie/11": MOVIE}, {"id": 11})
    assert context.sent[0].url.path == "/api/v3/movie/11"
    assert by_id.model_dump()["items"][0]["tmdb_id"] == 4242
    assert "/movies" not in dumped(by_id)

    other = {**MOVIE, "id": 12, "title": "Other", "sortTitle": "other", "originalTitle": None}
    other["alternateTitles"] = []
    found, _ = await call(
        RADARR, "radarr_item", {"/api/v3/movie": [MOVIE, other]}, {"title": "d'exemple"}
    )
    assert [m["id"] for m in found.model_dump()["items"]] == [11]


@pytest.mark.parametrize("arguments", [{}, {"id": 1, "title": "x"}, {"title": ""}])
async def test_item_needs_exactly_one_id_or_title(arguments: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        tool(RADARR, "radarr_item").input_model.model_validate_json(json.dumps(arguments))


async def test_a_wrong_shape_is_a_tool_error() -> None:
    with pytest.raises(ToolError, match="expected shape"):
        await call(RADARR, "radarr_item", {"/api/v3/movie/11": [MOVIE]}, {"id": 11})


async def test_names_and_titles_are_redacted_before_they_are_fenced() -> None:
    leaky = "user@example.com 192.0.2.77"
    movie = {**MOVIE, "title": leaky, "studio": leaky}
    record = {**QUEUE["records"][0], "downloadClient": leaky, "indexer": leaky, "movie": movie}
    output, _ = await call(RADARR, "radarr_queue", {"/api/v3/queue": {"records": [record]}})
    found, _ = await call(RADARR, "radarr_item", {"/api/v3/movie/11": movie}, {"id": 11})
    for body in (dumped(output), dumped(found)):
        assert "user@example.com" not in body
        assert "192.0.2.77" not in body


UNKNOWN_DOWNLOAD = {
    "title": "Some.Other.Film.2020.1080p.WEB-DL",
    "status": "completed",
    "trackedDownloadStatus": "warning",
    "trackedDownloadState": "importBlocked",
    "protocol": "torrent",
    "downloadClient": "qBittorrent",
    "downloadId": "FEDCBA9876543210FEDCBA9876543210FEDCBA98",
    "outputPath": "/downloads/complete/Some.Other.Film",
    "statusMessages": [
        {
            "title": "Some.Other.Film.2020.1080p.WEB-DL",
            "messages": ["Unknown Movie. Unable to identify correct movie"],
        }
    ],
}


async def test_downloads_the_app_does_not_recognize_are_listed_and_marked() -> None:
    whole = {"totalRecords": 2, "records": [QUEUE["records"][0], UNKNOWN_DOWNLOAD]}
    output, context = await call(RADARR, "radarr_queue", {"/api/v3/queue": whole})
    [request] = context.sent
    assert request.url.params["includeUnknownMovieItems"] == "true"
    data = output.model_dump()
    assert [i["unknown"] for i in data["items"]] == [False, True]
    assert (data["total"], data["known_total"], data["unknown_total"]) == (2, 1, 1)
    assert data["items"][1]["messages"] == [
        "<<untrusted:radarr.queue.message>>Unknown Movie. Unable to identify correct movie<</>>"
    ]
    lines = output.text().splitlines()
    assert lines[0] == "radarr main: 2 of 2 queued (1 known to Radarr, 1 not recognized by it)"
    assert lines[1].startswith("importBlocked: <<untrusted:radarr.movie.title>>Example Film")
    assert lines[2].startswith("importBlocked: not recognized by Radarr: <<untrusted:radarr.queue")
    body = dumped(output)
    for leaked in ("FEDCBA98", "/downloads/complete/Some.Other.Film"):
        assert leaked not in body


async def test_a_queue_with_none_of_them_says_nothing_of_them() -> None:
    whole = {"totalRecords": 1, "records": [QUEUE["records"][0]]}
    output, context = await call(RADARR, "radarr_queue", {"/api/v3/queue": whole})
    assert len(context.sent) == 1
    data = output.model_dump()
    assert (data["known_total"], data["unknown_total"]) == (1, 0)
    assert output.text().splitlines()[0] == "radarr main: 1 of 1 queued"


async def test_the_flag_that_lists_them_is_a_read_of_the_queue_and_nothing_else() -> None:
    rule = next(r for r in REQUESTS.rules if r.name == "queue")
    assert (rule.method, rule.path) == ("GET", "/api/v3/queue")
    assert rule.free_query == {"pageSize", "includeUnknownMovieItems", "movieIds"}
    base = BASE + "/api/v3/queue?page=1&includeMovie=true"
    REQUESTS.match(httpx.Request("GET", base + "&includeUnknownMovieItems=true"))
    for refused in (
        httpx.Request("POST", base),
        httpx.Request("DELETE", BASE + "/api/v3/queue/1?removeFromClient=false"),
        httpx.Request("GET", base + "&blocklist=true"),
    ):
        with pytest.raises(RequestNotAllowed):
            REQUESTS.match(refused)


def _paged(records: list[dict[str, Any]]) -> Any:
    """A list as Radarr pages it: by ``page`` and ``pageSize``, with the total of all of it."""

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


def _movies(count: int) -> list[dict[str, Any]]:
    return [
        {**MOVIE, "id": n, "title": f"Film {n:04d}", "alternateTitles": []} for n in range(count)
    ]


async def test_an_existing_call_gives_the_answer_it_gave_with_no_new_field() -> None:
    for name, path in (("radarr_history", "history"), ("radarr_missing", "wanted/missing")):
        records = _movies(3) if name == "radarr_missing" else HISTORY["records"]
        output, context = await call(RADARR, name, {f"/api/v3/{path}": _paged(records)})
        assert "offset" not in json.loads(dumped(output))
        assert dict(context.sent[0].url.params)["page"] == "1"
        assert output.model_dump()["truncated"] is False


async def test_missing_pages_by_offset_with_the_total_and_no_gap() -> None:
    answers = {"/api/v3/wanted/missing": _paged(_movies(25))}
    seen: list[int] = []
    for offset in (0, 10, 20):
        output, _ = await call(RADARR, "radarr_missing", answers, {"limit": 10, "offset": offset})
        data = output.model_dump()
        assert data["total"] == 25
        seen += [m["id"] for m in data["items"]]
        assert data["truncated"] is (offset + data["returned"] < 25)
        assert data.get("offset", 0) == offset
    assert seen == list(range(25))
    output, _ = await call(RADARR, "radarr_missing", answers, {"limit": 10, "offset": 10})
    assert output.text().splitlines()[0] == "radarr main: 10 of 25 missing movies (items 11 to 20)"


async def test_an_offset_between_two_pages_reads_both_and_an_offset_past_the_end_none() -> None:
    answers = {"/api/v3/wanted/missing": _paged(_movies(25))}
    output, context = await call(RADARR, "radarr_missing", answers, {"limit": 10, "offset": 15})
    assert [(r.url.params["page"], r.url.params["pageSize"]) for r in context.sent] == [
        ("2", "10"),
        ("3", "10"),
    ]
    assert [m["id"] for m in output.model_dump()["items"]] == list(range(15, 25))
    past, _ = await call(RADARR, "radarr_missing", answers, {"offset": 500})
    data = past.model_dump()
    assert (data["total"], data["returned"], data["truncated"]) == (25, 0, False)


async def test_missing_is_filtered_by_movie_id_or_title_over_every_page() -> None:
    movies = _movies(1_200)
    movies[777] = {**movies[777], "alternateTitles": [{"title": "Beispielfilm"}]}
    answers = {"/api/v3/wanted/missing": _paged(movies)}
    by_id, context = await call(RADARR, "radarr_missing", answers, {"movie_id": 777})
    assert [m["id"] for m in by_id.model_dump()["items"]] == [777]
    assert [r.url.params["page"] for r in context.sent] == ["1", "2", "3"]
    by_title, _ = await call(
        RADARR, "radarr_missing", answers, {"title": "FILM 07", "limit": 4, "offset": 10}
    )
    data = by_title.model_dump()
    assert data["total"] == 100
    assert [m["id"] for m in data["items"]] == [710, 711, 712, 713]
    alternate, _ = await call(RADARR, "radarr_missing", answers, {"title": "beispiel"})
    assert [m["id"] for m in alternate.model_dump()["items"]] == [777]
    both, _ = await call(RADARR, "radarr_missing", answers, {"title": "film 07", "movie_id": 5})
    assert both.model_dump()["total"] == 0


async def test_a_title_of_only_marks_and_a_bad_id_are_refused() -> None:
    answers = {"/api/v3/wanted/missing": _paged(_movies(2))}
    with pytest.raises(BadArguments, match="title: give at least one letter") as caught:
        await call(RADARR, "radarr_missing", answers, {"title": " "})
    assert reasons.of(caught.value) == "bad arguments"
    for bad in ({"movie_id": 0}, {"offset": -1}, {"offset": 1_000_001}, {"title": ""}):
        with pytest.raises(ValidationError):
            tool(RADARR, "radarr_missing").input_model.model_validate_json(json.dumps(bad))


async def test_history_pages_by_offset_newest_first() -> None:
    events = [{**HISTORY["records"][0], "id": n} for n in range(30)]
    output, context = await call(
        RADARR,
        "radarr_history",
        {"/api/v3/history": _paged(events)},
        {"limit": 10, "offset": 20, "event": "grabbed"},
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
    {
        "path": "/movies",
        "label": "",
        "freeSpace": 4_000_000_000_000,
        "totalSpace": 10_000_000_000_000,
    },
    {"path": "/", "label": "root", "freeSpace": 20_000_000_000, "totalSpace": 100_000_000_000},
]
ROOTFOLDERS = [
    {
        "id": 1,
        "path": "/movies/all",
        "accessible": True,
        "freeSpace": 4_000_000_000_000,
        "unmappedFolders": [{"name": "Secret Folder", "path": "/movies/all/Secret Folder"}],
    },
]


async def test_two_disks_are_told_apart_when_paths_are_hidden() -> None:
    from mcparr.masking_policy import MaskPolicy
    from mcparr.masking_policy import ValueKind as V
    from mcparr.safety import shown

    offered = frozenset({V.ADDRESS, V.EMAIL, V.USER_NAME, V.FILE_PATH, V.TRACKER_NAME})
    policy = MaskPolicy({"radarr": offered - {V.FILE_PATH}}, {"radarr": offered})
    disks = [
        {"path": "/mnt/media/movies", "freeSpace": 1, "totalSpace": 10},
        {"path": "/mnt/other/stuff", "freeSpace": 5, "totalSpace": 10},
    ]
    answers = {"/api/v3/diskspace": disks, "/api/v3/rootfolder": []}
    with shown.calling(policy, "radarr"):
        output, _ = await call(RADARR, "radarr_storage", answers)
    body = dumped(output)
    assert "/mnt/" not in body
    assert "media" not in body
    assert [(d["disk"], d["percent_used"]) for d in output.model_dump()["disks"]] == [
        (1, 90.0),
        (2, 50.0),
    ]


async def test_the_storage_requests_are_reads_of_the_two_routes() -> None:
    for name in ("diskspace", "rootfolder"):
        rule = next(r for r in REQUESTS.rules if r.name == name)
        assert (rule.method, rule.free_query, rule.fixed_query) == ("GET", frozenset(), {})
    for refused in (
        httpx.Request("POST", BASE + "/api/v3/rootfolder"),
        httpx.Request("DELETE", BASE + "/api/v3/rootfolder/1"),
        httpx.Request("GET", BASE + "/api/v3/filesystem?path=/"),
    ):
        with pytest.raises(RequestNotAllowed):
            REQUESTS.match(refused)


async def test_storage_text_is_masked_like_any_text_from_outside() -> None:
    leaky = "share on 192.0.2.77 for user@example.com http://203.0.113.5/x?apikey=fake-api-key-5555"
    answers = {
        "/api/v3/diskspace": [{"path": "/mnt", "label": leaky, "freeSpace": 1, "totalSpace": 2}],
        "/api/v3/rootfolder": [{"id": 1, "path": "/mnt/" + leaky, "accessible": True}],
    }
    output, _ = await call(RADARR, "radarr_storage", answers)
    body = dumped(output)
    for leaked in ("192.0.2.77", "user@example.com", "fake-api-key-5555"):
        assert leaked not in body
    assert "<<untrusted:radarr.disk.label>>" in body


async def test_the_queue_is_one_request_and_its_counts_are_of_the_rows_it_read() -> None:
    rows = [UNKNOWN_DOWNLOAD, QUEUE["records"][0], UNKNOWN_DOWNLOAD, UNKNOWN_DOWNLOAD]
    whole = {"totalRecords": 4, "records": rows}
    output, context = await call(RADARR, "radarr_queue", {"/api/v3/queue": whole}, {"limit": 2})
    assert len(context.sent) == 1
    data = output.model_dump()
    assert [i["unknown"] for i in data["items"]] == [True, False]
    assert (data["total"], data["known_total"], data["unknown_total"]) == (4, 1, 3)


async def test_a_queue_of_more_rows_than_one_request_reads_does_not_claim_a_count() -> None:
    whole = {"totalRecords": 501, "records": [UNKNOWN_DOWNLOAD] * 500}
    output, context = await call(RADARR, "radarr_queue", {"/api/v3/queue": whole}, {"limit": 5})
    assert len(context.sent) == 1
    data = output.model_dump()
    assert (data["known_total"], data["unknown_total"]) == (None, None)
    assert "not counted: more than 500 rows are queued" in output.text()


async def test_an_unknown_row_with_no_title_still_reads_as_one() -> None:
    row = {"status": "completed", "trackedDownloadState": "importBlocked"}
    output, _ = await call(
        RADARR, "radarr_queue", {"/api/v3/queue": {"totalRecords": 1, "records": [row]}}
    )
    assert output.model_dump()["items"][0]["unknown"] is True
    assert "not recognized by Radarr: (no title)" in output.text()


def _history_rows(count: int, movie_id: int = 11) -> list[dict[str, Any]]:
    """Rows newest first, a day apart (the 20th down), ids 1000 down."""
    return [
        {
            **HISTORY["records"][0],
            "id": 1000 - n,
            "movieId": movie_id,
            "date": f"2026-12-{20 - n:02d}T07:00:00Z",
        }
        for n in range(count)
    ]


async def test_history_for_a_movie_is_one_page_of_the_paged_list() -> None:
    answers = {"/api/v3/history": _paged(_history_rows(30))}
    output, context = await call(
        RADARR, "radarr_history", answers, {"movie_id": 11, "event": "grabbed", "limit": 10}
    )
    [sent] = context.sent
    assert dict(sent.url.params) == {
        "page": "1",
        "pageSize": "10",
        "includeMovie": "true",
        "sortKey": "date",
        "sortDirection": "descending",
        "eventType": "1",
        "movieIds": "11",
    }
    data = output.model_dump()
    assert (data["total"], data["returned"], data["truncated"]) == (30, 10, True)


async def test_since_drops_older_rows_and_the_total_is_exact_when_the_page_reached_one() -> None:
    answers = {"/api/v3/history": _paged(_history_rows(15))}
    output, context = await call(
        RADARR, "radarr_history", answers, {"since": "2026-12-16", "limit": 10}
    )
    assert len(context.sent) == 1
    data = output.model_dump()
    assert len(data["items"]) == 5
    assert (data["total"], data["truncated"]) == (5, False)


async def test_since_with_a_full_page_of_newer_rows_does_not_count() -> None:
    answers = {"/api/v3/history": _paged(_history_rows(15))}
    output, _ = await call(RADARR, "radarr_history", answers, {"since": "2026-12-01", "limit": 5})
    data = output.model_dump()
    assert (data["total"], data["returned"], data["truncated"]) == (None, 5, True)
    assert "5 of more than 5 history events" in output.text()


async def test_an_app_that_ignores_the_movie_filter_is_named_and_not_believed() -> None:
    answers = {"/api/v3/history": _paged([*_history_rows(2), *_history_rows(1, movie_id=9)])}
    with pytest.raises(
        UnexpectedAnswer, match=r"Radarr 5\.2 and later can filter its history by movie"
    ) as caught:
        await call(RADARR, "radarr_history", answers, {"movie_id": 11})
    assert reasons.of(caught.value) == "unexpected answer"


DISKSPACE = [
    {"path": "/", "label": "", "freeSpace": 50_000_000_000, "totalSpace": 100_000_000_000},
    {"path": "/config", "label": "", "freeSpace": 50_000_000_000, "totalSpace": 100_000_000_000},
    {
        "path": "/movies",
        "label": "",
        "freeSpace": 4_000_000_000_000,
        "totalSpace": 10_000_000_000_000,
    },
]
ROOTFOLDERS = [
    {
        "id": 1,
        "path": "/movies/all",
        "accessible": True,
        "freeSpace": 4_000_000_000_000,
        "unmappedFolders": [{"name": "Secret Folder", "path": "/movies/all/Secret Folder"}],
    },
]


async def test_storage_reads_the_two_routes_and_groups_mounts_of_one_file_system() -> None:
    answers = {"/api/v3/diskspace": DISKSPACE, "/api/v3/rootfolder": ROOTFOLDERS}
    output, context = await call(RADARR, "radarr_storage", answers)
    assert sorted((r.method, r.url.path) for r in context.sent) == [
        ("GET", "/api/v3/diskspace"),
        ("GET", "/api/v3/rootfolder"),
    ]
    data = output.model_dump()
    assert [(d["disk"], d["mounts"], d["percent_used"]) for d in data["disks"]] == [
        (2, 1, 60.0),
        (1, 2, 50.0),
    ]
    [root] = data["root_folders"]
    assert (root["disk"], root["free"], "size_bytes" in root) == (2, "3.6 TiB", False)
    assert "Secret Folder" not in dumped(output)


async def test_the_media_on_a_share_that_is_90_percent_full_leads_the_answer() -> None:
    # Radarr lists fixed and network drives (DiskSpaceService.cs), so the share has its size.
    answers = {
        "/api/v3/diskspace": [
            {"path": "/", "label": "", "freeSpace": 90_000_000_000, "totalSpace": 100_000_000_000},
            {"path": "/share", "label": "", "freeSpace": 10**12, "totalSpace": 10**13},
        ],
        "/api/v3/rootfolder": [
            {"id": 1, "path": "/share/movies", "accessible": True, "freeSpace": 10**12},
        ],
    }
    output, _ = await call(RADARR, "radarr_storage", answers)
    first = output.text().splitlines()[0]
    assert first.startswith(
        "main: root folder 1 has 931.3 GiB free, on disk 2 (90.0% used of 9.1 TiB)"
    )
    assert "fixed and network drives" in tool(RADARR, "radarr_storage").description


async def test_a_root_folder_on_no_listed_disk_says_so() -> None:
    answers = {
        "/api/v3/diskspace": DISKSPACE[:1],
        "/api/v3/rootfolder": [{"id": 3, "path": "/elsewhere", "accessible": True, "freeSpace": 9}],
    }
    output, _ = await call(RADARR, "radarr_storage", answers)
    lines = output.text().splitlines()
    assert "root folder 3 has 9 B free, its size is not known" in lines[0]
    assert "none of the disks Radarr lists" in lines[1]


async def test_a_near_name_is_not_the_same_mount() -> None:
    answers = {
        "/api/v3/diskspace": [
            {"path": "/tv", "freeSpace": 1, "totalSpace": 10},
            {"path": "/tv2", "freeSpace": 2, "totalSpace": 10},
        ],
        "/api/v3/rootfolder": [{"id": 1, "path": "/tv2/x", "accessible": True, "freeSpace": 2}],
    }
    output, _ = await call(RADARR, "radarr_storage", answers)
    assert output.model_dump()["root_folders"][0]["disk"] == 2


async def test_a_history_that_came_sorted_by_something_else_is_refused() -> None:
    swapped = {**HISTORY, "sortKey": "movieMetadata.sortTitle"}
    with pytest.raises(UnexpectedAnswer, match="did not come sorted by date, descending") as caught:
        await call(RADARR, "radarr_history", {"/api/v3/history": swapped}, {"since": "2026-12-01"})
    assert reasons.of(caught.value) == "unexpected answer"


async def test_an_empty_missing_list_says_it_may_be_a_filter_or_nothing_missing() -> None:
    answers = {"/api/v3/wanted/missing": _paged([])}
    output, _ = await call(RADARR, "radarr_missing", answers, {})
    assert "0 of 0" in output.text().splitlines()[0]
    assert "(none match, or nothing is missing)" in output.text().splitlines()[0]
    filtered, _ = await call(RADARR, "radarr_missing", answers, {"title": "nothing like it"})
    assert "(none match, or nothing is missing)" in filtered.text().splitlines()[0]


async def test_a_history_stated_by_half_is_refused_and_an_unsorted_one_is_read_by_its_dates() -> (
    None
):
    rows = _history_rows(3)
    half = {"sortKey": "sourceTitle", "totalRecords": 3, "records": rows}
    with pytest.raises(UnexpectedAnswer):
        await call(RADARR, "radarr_history", {"/api/v3/history": half}, {})
    one = {"totalRecords": 1, "records": rows[:1]}
    output, _ = await call(RADARR, "radarr_history", {"/api/v3/history": one}, {})
    assert output.model_dump()["order_unproven"] is True
    assert "without proof" in output.text()
    many = {"totalRecords": 3, "records": rows}
    output, _ = await call(RADARR, "radarr_history", {"/api/v3/history": many}, {})
    assert "order_unproven" not in output.model_dump()


async def test_since_past_the_end_is_not_truncated() -> None:
    answers = {"/api/v3/history": _paged(_history_rows(15))}
    later, _ = await call(
        RADARR, "radarr_history", answers, {"since": "2026-12-16", "limit": 5, "offset": 10}
    )
    data = later.model_dump()
    assert (data["total"], data["items"], data["truncated"]) == (None, [], False)


async def test_a_title_that_matches_no_movie_does_not_read_as_an_empty_library() -> None:
    output, _ = await call(RADARR, "radarr_item", {"/api/v3/movie": [MOVIE]}, {"title": "zzqx"})
    assert output.text() == "radarr main: no movie matches the title"
