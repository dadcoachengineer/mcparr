"""Why a download failed, and one title's downloads, in Sonarr, Radarr and Lidarr (#531).

The reason is the one named text of a history record's ``data``; the rest of ``data`` can hold a
download link with a key and is never returned. A queue is asked for one series, movie or artist
with the app's own parameter where it has one, and filtered here as well.
"""

from __future__ import annotations

import json
from typing import Any

import pytest
from kind_harness import call, dumped, tool
from pydantic import ValidationError

from mcparr import download_code
from mcparr.kinds.lidarr import LIDARR
from mcparr.kinds.radarr import RADARR
from mcparr.kinds.sonarr import SONARR
from mcparr.outbound.rules import RequestNotAllowed

pytestmark = pytest.mark.anyio

KEY = "fake-api-key-9999"
LINK = f"https://indexer.example.com/api?apikey={KEY}"
ID = "ABCDEF0123456789ABCDEF0123456789ABCDEF01"


def fenced(kind: str, field: str, value: str) -> str:
    return f"<<untrusted:{kind}.{field}>>{value}<</>>"


def record(event: str, data: object, **fields: Any) -> dict[str, Any]:
    return {
        "date": "2026-12-16T07:00:00Z",
        "eventType": event,
        "sourceTitle": "Example.Release.1080p",
        "downloadId": ID,
        "quality": {"quality": {"name": "WEBDL-1080p"}},
        "data": data,
        **fields,
    }


def history(records: list[dict[str, Any]]) -> dict[str, Any]:
    return {"totalRecords": len(records), "records": records}


# --- the reason of a history event --------------------------------------------------------------


async def test_a_failed_download_gives_its_message_and_nothing_else_of_its_data() -> None:
    rows = [
        record(
            "downloadFailed",
            {"message": "Manually marked as failed", "downloadUrl": LINK, "indexer": "Example"},
            seriesId=7,
            episodeId=70,
        )
    ]
    output, _ = await call(SONARR, "sonarr_history", {"/api/v3/history": history(rows)})
    [event] = output.model_dump()["items"]
    assert event["reason"] == fenced("sonarr", "history.reason", "Manually marked as failed")
    body = dumped(output)
    for leaked in (KEY, "indexer.example.com", 'Example"', ID):
        assert leaked not in body
    assert "reason" in output.model_dump()["items"][0]


@pytest.mark.parametrize(
    ("key", "event"),
    [("Message", "downloadFailed"), ("message", "downloadIgnored"), ("MESSAGE", "downloadFailed")],
)
async def test_the_key_is_found_in_any_case_and_an_ignored_download_has_one(
    key: str, event: str
) -> None:
    rows = [record(event, {key: "Release is blocked", "other": "x"})]
    output, _ = await call(RADARR, "radarr_history", {"/api/v3/history": history(rows)})
    [item] = output.model_dump()["items"]
    assert item["reason"] == fenced("radarr", "history.reason", "Release is blocked")


@pytest.mark.parametrize(
    ("kind", "name", "path", "event"),
    [
        (SONARR, "sonarr_history", "/api/v3/history", "episodeFileDeleted"),
        (RADARR, "radarr_history", "/api/v3/history", "movieFileDeleted"),
        (LIDARR, "lidarr_history", "/api/v1/history", "trackFileDeleted"),
    ],
)
async def test_a_deleted_file_gives_the_reason_it_was_deleted(
    kind: Any, name: str, path: str, event: str
) -> None:
    rows = [record(event, {"reason": "Upgrade", "message": "not for this event"})]
    output, _ = await call(kind, name, {path: history(rows)})
    [item] = output.model_dump()["items"]
    assert item["reason"] == fenced(name.split("_")[0], "history.reason", "Upgrade")


@pytest.mark.parametrize(
    ("kind", "name", "path"),
    [
        (SONARR, "sonarr_history", "/api/v3/history"),
        (RADARR, "radarr_history", "/api/v3/history"),
        (LIDARR, "lidarr_history", "/api/v1/history"),
    ],
)
async def test_an_event_without_a_reason_has_no_field_and_old_answers_are_as_before(
    kind: Any, name: str, path: str
) -> None:
    rows = [
        record("grabbed", {"message": "a grab has no reason", "downloadUrl": LINK}),
        record("downloadFailed", None),
        record("downloadFailed", ["message"]),
        record("downloadFailed", {"other": "x"}),
        record("downloadFailed", {"message": 5}),
        record("downloadFailed", {"message": ""}),
    ]
    output, _ = await call(kind, name, {path: history(rows)})
    for item in output.model_dump()["items"]:
        assert "reason" not in item
    assert "reason" not in dumped(output)
    assert KEY not in dumped(output)


async def test_a_long_reason_is_cut_and_a_held_value_or_the_download_id_in_it_is_hidden() -> None:
    long = "Failed. " + "x" * 2000
    rows = [
        record("downloadFailed", {"message": long}),
        record("downloadFailed", {"message": f"Client said {ID.lower()} was removed"}),
    ]
    output, _ = await call(SONARR, "sonarr_history", {"/api/v3/history": history(rows)})
    first, second = output.model_dump()["items"]
    assert 100 < len(first["reason"]) < 700
    assert ID.lower() not in second["reason"]
    assert download_code.code(ID) in second["reason"]


async def test_the_reason_leads_the_description_of_each_history() -> None:
    for kind, name in ((SONARR, "sonarr_history"), (RADARR, "radarr_history")):
        assert "`reason`" in tool(kind, name).description
    assert "`reason`" in tool(LIDARR, "lidarr_history").description


# --- one title's downloads ----------------------------------------------------------------------


def sonarr_row(series: int, episode: int, season: int = 1, **fields: Any) -> dict[str, Any]:
    return {
        "title": f"Show.{series}.S{season:02d}E{episode:02d}",
        "seriesId": series,
        "episodeId": episode,
        "seasonNumber": season,
        "status": "downloading",
        "trackedDownloadStatus": "warning",
        "trackedDownloadState": "downloading",
        "downloadId": f"{series:02d}{episode:02d}" + "AB" * 18,
        "errorMessage": "stalled",
        **fields,
    }


def queue(rows: list[dict[str, Any]], total: int | None = None) -> dict[str, Any]:
    return {"totalRecords": len(rows) if total is None else total, "records": rows}


async def test_sonarr_asks_for_one_series_and_counts_only_its_rows() -> None:
    rows = [sonarr_row(7, 1), sonarr_row(7, 2, season=2), sonarr_row(8, 3)]
    output, context = await call(
        SONARR, "sonarr_queue", {"/api/v3/queue": queue(rows)}, {"series_id": 7}
    )
    sent = context.sent[0]
    assert sent.url.params["seriesIds"] == "7"
    assert [r.url.path for r in context.sent] == ["/api/v3/queue", "/api/v3/queue/status"]
    data = output.model_dump()
    # An app that ignored the parameter sent all three: the third is dropped here.
    assert [i["episode_id"] for i in data["items"]] == [1, 2]
    assert (data["total"], data["returned"], data["truncated"]) == (2, 2, False)
    # Nothing is claimed of the downloads Sonarr cannot match: they are not in a filtered list.
    assert (data["known_total"], data["unknown_total"]) == (None, None)
    assert "note" not in data


async def test_sonarr_asks_for_one_episode_or_one_season() -> None:
    rows = [sonarr_row(7, 1), sonarr_row(7, 2, season=2), sonarr_row(7, 3, season=2)]
    answers = {"/api/v3/queue": queue(rows)}
    one, _ = await call(SONARR, "sonarr_queue", answers, {"episode_id": 3})
    assert [i["episode_id"] for i in one.model_dump()["items"]] == [3]
    season, context = await call(SONARR, "sonarr_queue", answers, {"series_id": 7, "season": 2})
    assert [i["episode_id"] for i in season.model_dump()["items"]] == [2, 3]
    assert season.model_dump()["total"] == 2
    assert dict(context.sent[0].url.params)["seriesIds"] == "7"
    nested = sonarr_row(7, 9)
    del nested["seasonNumber"]
    nested["episode"] = {"seasonNumber": 4}
    found, _ = await call(
        SONARR, "sonarr_queue", {"/api/v3/queue": queue([nested])}, {"series_id": 7, "season": 4}
    )
    assert found.model_dump()["total"] == 1
    none, _ = await call(
        SONARR, "sonarr_queue", {"/api/v3/queue": queue(rows)}, {"series_id": 7, "season": 9}
    )
    assert (none.model_dump()["total"], none.model_dump()["items"]) == (0, [])


async def test_a_season_needs_its_series_and_the_ids_have_limits() -> None:
    model = tool(SONARR, "sonarr_queue").input_model
    with pytest.raises(ValidationError, match="series_id"):
        model.model_validate_json('{"season": 2}')
    for bad in ('{"series_id": 0}', '{"series_id": 2147483648}', '{"episode_id": 0}'):
        with pytest.raises(ValidationError):
            model.model_validate_json(bad)
    for name in ("series_id", "episode_id", "season"):
        schema = model.model_json_schema()["properties"][name]
        assert "description" in schema


async def test_the_queue_without_a_filter_is_as_before() -> None:
    rows = [sonarr_row(7, 1), sonarr_row(8, 3)]
    output, context = await call(SONARR, "sonarr_queue", {"/api/v3/queue": queue(rows)})
    assert "seriesIds" not in context.sent[0].url.params
    data = output.model_dump()
    assert (data["total"], data["returned"]) == (2, 2)
    assert "note" not in data


async def test_a_big_queue_and_a_filter_the_app_lacks_says_it_may_have_missed_rows() -> None:
    rows = [sonarr_row(7, n) for n in range(1, 4)]
    answers = {"/api/v3/queue": queue(rows, total=900)}
    output, _ = await call(SONARR, "sonarr_queue", answers, {"series_id": 7, "episode_id": 2})
    data = output.model_dump()
    assert (data["total"], data["returned"], data["truncated"]) == (1, 1, True)
    assert (data["known_total"], data["unknown_total"]) == (None, None)
    assert "only the first 500 rows were searched" in data["note"]
    assert data["note"] in output.text()
    # An older app that ignored the series parameter sent the first 500 of everything.
    mixed = {"/api/v3/queue": queue([sonarr_row(7, 1), sonarr_row(8, 2)], total=900)}
    older, _ = await call(SONARR, "sonarr_queue", mixed, {"series_id": 7})
    assert older.model_dump()["total"] == 1
    assert "note" in older.model_dump()
    # An app that filtered by series itself says how many: its count stands.
    own, _ = await call(SONARR, "sonarr_queue", answers, {"series_id": 7})
    assert own.model_dump()["total"] == 900
    # Its other rows are out of reach of an offset, and nothing invites to one.
    assert "cannot be reached" in own.model_dump()["note"]


def radarr_row(movie: int, **fields: Any) -> dict[str, Any]:
    return {
        "title": f"Movie.{movie}",
        "movieId": movie,
        "status": "downloading",
        "downloadId": f"{movie:02d}" + "CD" * 19,
        **fields,
    }


async def test_radarr_asks_for_one_movie() -> None:
    rows = [radarr_row(3), radarr_row(4)]
    output, context = await call(
        RADARR, "radarr_queue", {"/api/v3/queue": queue(rows)}, {"movie_id": 3}
    )
    assert context.sent[0].url.params["movieIds"] == "3"
    data = output.model_dump()
    assert [i["movie_id"] for i in data["items"]] == [3]
    assert data["total"] == 1
    with pytest.raises(ValidationError):
        tool(RADARR, "radarr_queue").input_model.model_validate_json('{"movie_id": 0}')


def lidarr_row(artist: int, album: int, **fields: Any) -> dict[str, Any]:
    return {
        "title": f"Artist.{artist}.Album.{album}",
        "artistId": artist,
        "albumId": album,
        "status": "downloading",
        "downloadId": f"{artist:02d}{album:02d}" + "EF" * 18,
        "artist": {"artistName": f"Artist {artist}"},
        "album": {"id": album, "title": f"Album {album}"},
        **fields,
    }


async def test_lidarr_asks_for_one_artist_or_one_album() -> None:
    rows = [lidarr_row(1, 10), lidarr_row(1, 11), lidarr_row(2, 20)]
    answers = {"/api/v1/queue": queue(rows)}
    artist, context = await call(LIDARR, "lidarr_queue", answers, {"artist_id": 1})
    assert context.sent[0].url.params["artistIds"] == "1"
    assert [i["item"]["album_id"] for i in artist.model_dump()["items"]] == [10, 11]
    album, context = await call(LIDARR, "lidarr_queue", answers, {"album_id": 11})
    assert "artistIds" not in context.sent[0].url.params
    assert [i["item"]["album_id"] for i in album.model_dump()["items"]] == [11]
    assert album.model_dump()["total"] == 1
    both, _ = await call(LIDARR, "lidarr_queue", answers, {"artist_id": 2, "album_id": 11})
    assert both.model_dump()["items"] == []
    bare = lidarr_row(1, 12)
    del bare["albumId"]
    found, _ = await call(
        LIDARR, "lidarr_queue", {"/api/v1/queue": queue([bare])}, {"album_id": 12}
    )
    assert found.model_dump()["total"] == 1


async def test_lidarr_album_filter_on_a_big_queue_says_it_may_have_missed_rows() -> None:
    answers = {"/api/v1/queue": queue([lidarr_row(1, 10), lidarr_row(1, 11)], total=700)}
    output, _ = await call(LIDARR, "lidarr_queue", answers, {"album_id": 10})
    assert output.model_dump()["total"] == 1
    assert "Lidarr" in output.model_dump()["note"]
    own, _ = await call(LIDARR, "lidarr_queue", answers, {"artist_id": 1})
    assert own.model_dump()["total"] == 700
    # Its other rows are out of reach of an offset, and nothing invites to one.
    assert "cannot be reached" in own.model_dump()["note"]


async def test_the_queue_descriptions_lead_to_one_title_and_to_the_client() -> None:
    for kind, name, words in (
        (SONARR, "sonarr_queue", ("series_id", "episode_id")),
        (RADARR, "radarr_queue", ("movie_id",)),
        (LIDARR, "lidarr_queue", ("artist_id", "album_id")),
    ):
        description = tool(kind, name).description
        for word in words:
            assert f"`{word}`" in description
        assert "download client's tool" in description
    assert "sonarr_queue" in tool(SONARR, "sonarr_missing").description
    assert "radarr_queue" in tool(RADARR, "radarr_missing").description
    assert "lidarr_queue" in tool(LIDARR, "lidarr_missing").description
    assert "sonarr_queue" in tool(SONARR, "sonarr_item").description


# --- an episode with no file, and what is downloading for it ------------------------------------


SERIES = {"id": 7, "title": "Example Show", "seasons": [{"seasonNumber": 1}]}


def episode(number: int, has_file: bool) -> dict[str, Any]:
    return {
        "id": 700 + number,
        "seriesId": 7,
        "seasonNumber": 1,
        "episodeNumber": number,
        "title": f"Episode {number}",
        "monitored": True,
        "hasFile": has_file,
    }


async def test_a_stuck_episode_gives_its_queue_state_and_code_for_one_more_read() -> None:
    queued = sonarr_row(7, 702)
    queued["errorMessage"] = f"Stalled, see {LINK}"
    answers = {
        "/api/v3/series/7": SERIES,
        "/api/v3/episode": [episode(1, True), episode(2, False), episode(3, False)],
        "/api/v3/queue": queue([queued, sonarr_row(7, 702), sonarr_row(8, 703)]),
    }
    output, context = await call(SONARR, "sonarr_item", answers, {"id": 7, "episodes": True})
    assert [r.url.path for r in context.sent] == [
        "/api/v3/series/7",
        "/api/v3/episode",
        "/api/v3/queue",
    ]
    assert dict(context.sent[2].url.params) == {
        "page": "1",
        "pageSize": "500",
        "includeSeries": "true",
        "includeEpisode": "true",
        "seriesIds": "7",
    }
    one, two, three = output.model_dump()["season_episodes"]["items"]
    assert "download" not in one
    assert two["download"] == download_code.code(queued["downloadId"])
    assert (two["queue_state"], two["queue_status"]) == ("downloading", "warning")
    assert two["queue_error"].startswith("<<untrusted:sonarr.queue.error>>Stalled")
    assert KEY not in dumped(output)
    # Episode 3 is queued under another series' row only: nothing is claimed for it.
    assert "download" not in three
    assert queued["downloadId"] not in dumped(output)


async def test_a_season_whose_episodes_all_have_files_reads_no_queue() -> None:
    answers = {"/api/v3/series/7": SERIES, "/api/v3/episode": [episode(1, True), episode(2, True)]}
    output, context = await call(SONARR, "sonarr_item", answers, {"id": 7, "episodes": True})
    assert [r.url.path for r in context.sent] == ["/api/v3/series/7", "/api/v3/episode"]
    assert "queue" not in dumped(output)


async def test_an_episode_nobody_queued_has_no_queue_fields() -> None:
    answers = {
        "/api/v3/series/7": SERIES,
        "/api/v3/episode": [episode(2, False)],
        "/api/v3/queue": queue([]),
    }
    output, _ = await call(SONARR, "sonarr_item", answers, {"id": 7, "episodes": True})
    [only] = output.model_dump()["season_episodes"]["items"]
    assert not {"download", "queue_state", "queue_status", "queue_error"} & set(only)
    assert json.loads(dumped(output))


async def test_a_filter_the_app_lacks_is_partial_even_when_every_row_read_matches() -> None:
    # Every row read is episode 2, but 400 rows were not read, and the app did not filter by
    # episode: some of them may be episode 2 too.
    rows = [sonarr_row(7, 2) for _ in range(3)]
    answers = {"/api/v3/queue": queue(rows, total=900)}
    sonarr, _ = await call(SONARR, "sonarr_queue", answers, {"series_id": 7, "episode_id": 2})
    assert (sonarr.model_dump()["total"], sonarr.model_dump()["truncated"]) == (3, True)
    assert "there may be more for this title" in sonarr.model_dump()["note"]
    same = [lidarr_row(1, 10) for _ in range(3)]
    lidarr, _ = await call(
        LIDARR, "lidarr_queue", {"/api/v1/queue": queue(same, total=900)}, {"album_id": 10}
    )
    assert (lidarr.model_dump()["total"], lidarr.model_dump()["truncated"]) == (3, True)
    assert "note" in lidarr.model_dump()


# --- what a filtered queue leaves out -----------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "name", "base", "arguments", "rows", "app"),
    [
        (SONARR, "sonarr_queue", "/api/v3", {"series_id": 7}, [sonarr_row(7, 1)], "Sonarr"),
        (RADARR, "radarr_queue", "/api/v3", {"movie_id": 3}, [radarr_row(3)], "Radarr"),
        (LIDARR, "lidarr_queue", "/api/v1", {"artist_id": 1}, [lidarr_row(1, 10)], "Lidarr"),
    ],
)
async def test_a_filtered_queue_says_how_many_downloads_the_app_cannot_match(
    kind: Any, name: str, base: str, arguments: dict[str, Any], rows: list[Any], app: str
) -> None:
    answers = {f"{base}/queue": queue(rows), f"{base}/queue/status": {"unknownCount": 3}}
    output, context = await call(kind, name, answers, arguments)
    assert [r.url.path for r in context.sent] == [f"{base}/queue", f"{base}/queue/status"]
    data = output.model_dump()
    assert (data["known_total"], data["unknown_total"]) == (None, None)
    assert data["unmatched"]["count"] == 3
    assert data["unmatched"]["note"].startswith(f"3 downloads that {app} can't match to a")
    assert "read the queue without a filter" in output.text()
    # Told as the app told it: 0 only when it said 0.
    zero, _ = await call(
        kind, name, {**answers, f"{base}/queue/status": {"unknownCount": 0}}, arguments
    )
    assert zero.model_dump()["unmatched"]["count"] == 0
    assert "has no downloads it can't match" in zero.text()
    one, _ = await call(
        kind, name, {**answers, f"{base}/queue/status": {"unknownCount": 1}}, arguments
    )
    assert "1 download that" in one.text()
    assert "isn't in this list" in one.text()
    for bad in ({}, {"unknownCount": "3"}, {"unknownCount": None}, [1], "x"):
        unread, _ = await call(kind, name, {**answers, f"{base}/queue/status": bad}, arguments)
        assert unread.model_dump()["unmatched"]["count"] is None
        assert f"{app} may have downloads it can't match" in unread.text()
    # The status route fails: the list is still given.
    failed, _ = await call(kind, name, {f"{base}/queue": queue(rows)}, arguments)
    assert failed.model_dump()["unmatched"]["count"] is None
    assert failed.model_dump()["total"] == 1
    # No filter, no extra read, and the counts as before.
    plain, context = await call(kind, name, answers)
    assert [r.url.path for r in context.sent] == [f"{base}/queue"]
    assert "unmatched" not in plain.model_dump()
    assert plain.model_dump()["unknown_total"] == 0


def test_the_status_route_is_on_the_list_and_nothing_beyond_it_is() -> None:
    import httpx

    from mcparr.kinds import lidarr, radarr, sonarr

    for module, base in ((sonarr, "/api/v3"), (radarr, "/api/v3"), (lidarr, "/api/v1")):
        rule = next(r for r in module.REQUESTS.rules if r.name == "queue_status")
        assert (rule.method, rule.path, rule.free_query) == ("GET", f"{base}/queue/status", set())
        url = f"http://192.0.2.10:8989{base}/queue/status"
        module.REQUESTS.match(httpx.Request("GET", url))
        for refused in (httpx.Request("GET", url + "?x=1"), httpx.Request("POST", url)):
            with pytest.raises(RequestNotAllowed):
                module.REQUESTS.match(refused)


# --- the queue read of an episode list ----------------------------------------------------------


async def test_an_episode_list_survives_a_queue_that_cannot_be_read() -> None:
    answers = {"/api/v3/series/7": SERIES, "/api/v3/episode": [episode(1, False)]}
    output, context = await call(SONARR, "sonarr_item", answers, {"id": 7, "episodes": True})
    assert context.sent[-1].url.path == "/api/v3/queue"
    page = output.model_dump()["season_episodes"]
    assert page["returned"] == 1
    assert "download" not in page["items"][0]
    assert "the queue could not be read" in page["queue_note"]
    assert page["queue_note"] in output.text() or "queue" in page["queue_note"]
    junk = {**answers, "/api/v3/queue": [1, 2]}
    again, _ = await call(SONARR, "sonarr_item", junk, {"id": 7, "episodes": True})
    assert "queue_note" in again.model_dump()["season_episodes"]


async def test_a_queue_longer_than_one_read_says_some_downloads_may_be_missing() -> None:
    answers = {
        "/api/v3/series/7": SERIES,
        "/api/v3/episode": [episode(1, False)],
        "/api/v3/queue": queue([sonarr_row(7, 701)], total=900),
    }
    output, _ = await call(SONARR, "sonarr_item", answers, {"id": 7, "episodes": True})
    page = output.model_dump()["season_episodes"]
    assert "may be missing" in page["queue_note"]
    assert page["items"][0]["download"] is not None


async def test_several_rows_for_one_episode_give_their_number_and_the_worst_first() -> None:
    fine = sonarr_row(7, 701, errorMessage=None, trackedDownloadStatus="ok")
    fine["downloadId"] = "11" * 20
    warned = sonarr_row(7, 701, errorMessage=None, trackedDownloadStatus="warning")
    warned["downloadId"] = "22" * 20
    broken = sonarr_row(7, 701, errorMessage="Unpack failed", trackedDownloadStatus="ok")
    broken["downloadId"] = "33" * 20
    answers = {
        "/api/v3/series/7": SERIES,
        "/api/v3/episode": [episode(1, False)],
        "/api/v3/queue": queue([fine, warned, broken]),
    }
    output, _ = await call(SONARR, "sonarr_item", answers, {"id": 7, "episodes": True})
    [item] = output.model_dump()["season_episodes"]["items"]
    assert item["queue_rows"] == 3
    assert item["download"] == download_code.code("33" * 20)
    assert "Unpack failed" in item["queue_error"]
    only, _ = await call(
        SONARR,
        "sonarr_item",
        {**answers, "/api/v3/queue": queue([fine])},
        {"id": 7, "episodes": True},
    )
    assert "queue_rows" not in only.model_dump()["season_episodes"]["items"][0]
    # A warning comes before a row with nothing the matter.
    warn_first, _ = await call(
        SONARR,
        "sonarr_item",
        {**answers, "/api/v3/queue": queue([fine, warned])},
        {"id": 7, "episodes": True},
    )
    assert warn_first.model_dump()["season_episodes"]["items"][0]["download"] == (
        download_code.code("22" * 20)
    )
    # Of rows as bad as each other, the first the app listed.
    twin = {**fine, "downloadId": "44" * 20}
    first, _ = await call(
        SONARR,
        "sonarr_item",
        {**answers, "/api/v3/queue": queue([fine, twin])},
        {"id": 7, "episodes": True},
    )
    assert first.model_dump()["season_episodes"]["items"][0]["download"] == download_code.code(
        "11" * 20
    )


async def test_the_items_with_a_size_say_where_plays_are() -> None:
    for kind, name in ((SONARR, "sonarr_item"), (RADARR, "radarr_item")):
        description = tool(kind, name).description
        assert "no play data" in description
        assert "tautulli_history" in description


async def test_lidarr_history_leads_from_an_incomplete_import_to_the_queue() -> None:
    description = tool(LIDARR, "lidarr_history").description
    assert "albumImportIncomplete" in description
    assert "lidarr_queue" in description


# --- a tracker's name in a reason ---------------------------------------------------------------


@pytest.mark.parametrize(
    ("kind", "name", "path"),
    [
        (SONARR, "sonarr_history", "/api/v3/history"),
        (RADARR, "radarr_history", "/api/v3/history"),
        (LIDARR, "lidarr_history", "/api/v1/history"),
    ],
)
@pytest.mark.parametrize("key", ["indexer", "Indexer"])
async def test_an_indexer_in_a_reason_is_hidden_when_tracker_names_are(
    kind: Any, name: str, path: str, key: str
) -> None:
    from mcparr.masking_policy import MaskPolicy
    from mcparr.masking_policy import ValueKind as V
    from mcparr.safety import shown

    app = name.split("_")[0]
    offered = frozenset({V.ADDRESS, V.EMAIL, V.USER_NAME, V.FILE_PATH, V.TRACKER_NAME})
    rows = [
        record(
            "downloadFailed",
            {"message": "Quirkytracker said the torrent was removed", key: "Quirkytracker"},
        )
    ]
    answers = {path: history(rows)}
    with shown.calling(MaskPolicy({app: offered - {V.TRACKER_NAME}}, {app: offered}), app):
        hidden, _ = await call(kind, name, answers)
    assert "Quirkytracker" not in dumped(hidden)
    assert "removed" in dumped(hidden)
    with shown.calling(MaskPolicy({app: offered}, {app: offered}), app):
        visible, _ = await call(kind, name, answers)
    assert "Quirkytracker" in dumped(visible)


async def test_a_filter_the_app_ignored_marks_radarr_s_list_as_cut() -> None:
    rows = [radarr_row(3), radarr_row(4)]
    output, _ = await call(
        RADARR, "radarr_queue", {"/api/v3/queue": queue(rows, total=900)}, {"movie_id": 3}
    )
    data = output.model_dump()
    assert (data["total"], data["returned"], data["truncated"]) == (1, 1, True)
    assert "note" in data


# --- an indexer's name, in every text of every tool that reads queue or history rows -------------

NAME = "Quirkytracker"
SYNCED = f"{NAME} (Prowlarr)"
TEXT_KEYS = frozenset(
    {
        "title",
        "sourceTitle",
        "errorMessage",
        "downloadClient",
        "message",
        "messages",
        "artistName",
    }
)


def taint(value: Any, key: str = "") -> Any:
    """``value`` with the name said in every free text of it (the keys that hold the app's text)."""
    if isinstance(value, dict):
        return {k: taint(v, k) for k, v in value.items()}
    if isinstance(value, list):
        return [taint(v, key) for v in value]
    if isinstance(value, str) and key in TEXT_KEYS:
        return f"{value} via {NAME} again"
    return value


def _sonarr_rows() -> list[dict[str, Any]]:
    row = sonarr_row(7, 701, indexer=SYNCED)
    row["series"] = {"title": "Series", "id": 7}
    row["episode"] = {"title": "Ep", "seasonNumber": 1, "episodeNumber": 1}
    row["statusMessages"] = [{"title": "One", "messages": ["Blocked"]}]
    return [row]


def _history_rows(**extra: Any) -> list[dict[str, Any]]:
    return [
        record(
            "downloadFailed",
            {"message": "Failed", "indexer": SYNCED},
            series={"title": "Series"},
            episode={"title": "Ep", "seasonNumber": 1, "episodeNumber": 1},
            movie={"title": "Movie", "year": 2020},
            artist={"artistName": "Artist"},
            album={"id": 10, "title": "Album"},
            track={"title": "Track"},
            **extra,
        )
    ]


def _cases() -> list[tuple[Any, str, dict[str, Any], dict[str, Any]]]:
    queue_row = {"status": "downloading", "downloadId": ID, "indexer": SYNCED}
    movie_row = {**radarr_row(3), "movie": {"title": "Movie", "year": 2020}, **queue_row}
    album_row = {**lidarr_row(1, 10), **queue_row}
    sonarr_item_answers = {
        "/api/v3/series/7": SERIES,
        "/api/v3/episode": [episode(1, False)],
        "/api/v3/queue": queue([{**_sonarr_rows()[0], "episodeId": 701}]),
    }
    return [
        (SONARR, "sonarr_queue", {"/api/v3/queue": queue(_sonarr_rows())}, {}),
        (SONARR, "sonarr_history", {"/api/v3/history": history(_history_rows())}, {}),
        (SONARR, "sonarr_item", sonarr_item_answers, {"id": 7, "episodes": True}),
        (RADARR, "radarr_queue", {"/api/v3/queue": queue([movie_row])}, {}),
        (RADARR, "radarr_history", {"/api/v3/history": history(_history_rows())}, {}),
        (LIDARR, "lidarr_queue", {"/api/v1/queue": queue([album_row])}, {}),
        (LIDARR, "lidarr_history", {"/api/v1/history": history(_history_rows())}, {}),
    ]


def test_every_tool_that_reads_queue_or_history_rows_is_in_the_indexer_test() -> None:
    from mcparr.kinds import KINDS

    reading = {
        t.name
        for kind in ("sonarr", "radarr", "lidarr")
        for t in KINDS[kind].tools
        if {"queue", "history"} & set(t.requests)
    }
    assert reading == {name for _, name, _, _ in _cases()}


@pytest.mark.parametrize("index", range(7))
async def test_a_hidden_indexer_name_is_hidden_in_every_text_of_the_answer(index: int) -> None:
    from mcparr.masking_policy import MaskPolicy
    from mcparr.masking_policy import ValueKind as V
    from mcparr.safety import shown

    kind, name, answers, arguments = _cases()[index]
    app = name.split("_")[0]
    answers = {path: taint(body) for path, body in answers.items()}
    offered = frozenset({V.ADDRESS, V.EMAIL, V.USER_NAME, V.FILE_PATH, V.TRACKER_NAME})
    with shown.calling(MaskPolicy({app: offered}, {app: offered}), app):
        visible, _ = await call(kind, name, answers, arguments)
    # The name reaches the answer, so the next half proves something.
    assert NAME in dumped(visible)
    with shown.calling(MaskPolicy({app: offered - {V.TRACKER_NAME}}, {app: offered}), app):
        hidden, _ = await call(kind, name, answers, arguments)
    assert NAME not in dumped(hidden)
    assert NAME not in hidden.text()


def test_a_name_with_a_trailing_group_is_declared_bare_as_well() -> None:
    from mcparr.kinds.servarr import tracker_names

    assert tracker_names(["Example Tracker (Prowlarr)", "Plain"]) == [
        "Example Tracker (Prowlarr)",
        "Example Tracker",
        "Plain",
    ]
    # By the rule, not a list: any one trailing group.
    assert tracker_names(["Foo Bar (x) "]) == ["Foo Bar (x) ", "Foo Bar"]
    # Too little is left of it, or nothing, or it is not a name: only the name as it is.
    assert tracker_names(["X (Prowlarr)", "ab (y)", "(Prowlarr)", None, 5, ""]) == [
        "X (Prowlarr)",
        "ab (y)",
        "(Prowlarr)",
        "",
    ]
    # A group in the middle, or two nested, are not trailing groups.
    assert tracker_names(["A (b) c", "Name (a (b))"]) == ["A (b) c", "Name (a (b))"]


def test_the_worst_queue_row_counts_a_failed_status_and_an_unavailable_client() -> None:
    from mcparr.kinds.sonarr import _trouble

    assert _trouble({"status": "failed"}) == 0
    assert _trouble({"trackedDownloadState": "downloadClientUnavailable"}) == 0
    assert _trouble({"trackedDownloadStatus": "warning"}) == 1
    assert _trouble({"status": "downloading", "trackedDownloadState": "downloading"}) == 2


# --- a long queue: the cut, the unreadable rows and the filter ---


def serve_sonarr_queue(tmp_path: Any, mine: int, other: int, unreadable: int) -> Any:
    """A Sonarr (4.x: it filters by series) with ``mine`` long queue rows of series 7 and ``other``
    of series 8, and ``unreadable`` entries that are not rows in the answer for series 7."""
    import httpx
    import yaml

    from mcparr.cli import tool_names
    from mcparr.db import Database
    from mcparr.health import Health
    from mcparr.kinds import KINDS
    from mcparr.runtime import load_runtime
    from mcparr.service import McpService

    def long_row(series: int, n: int) -> dict[str, Any]:
        row = sonarr_row(series, 1000 * series + n)
        row["title"] = f"{n:03d}" + "t" * 100
        row["errorMessage"] = "e" * 400
        row["statusMessages"] = [{"title": "x", "messages": ["m" * 400, "n" * 400]}]
        return row

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/api/v3/queue/status":
            return httpx.Response(200, json={"unknownCount": 4})
        if request.url.path != "/api/v3/queue":
            return httpx.Response(404)
        wanted = request.url.params.get("seriesIds")
        series = [(7, mine), (8, other)] if wanted is None else [(7, mine)]
        rows: list[Any] = [long_row(s, n) for s, count in series for n in range(count)]
        total = len(rows)
        rows.extend(["not a row"] * unreadable)
        return httpx.Response(200, json={"totalRecords": total, "records": rows})

    config = {
        "instances": [
            {
                "kind": "sonarr",
                "name": "shows",
                "url": "http://192.0.2.10:8989",
                "credential": {"api_key": {"env": "ARR_KEY"}},
            }
        ]
    }
    (tmp_path / "config.yaml").write_text(yaml.safe_dump(config), encoding="utf-8")
    runtime = load_runtime(
        tmp_path,
        kinds={k: v.schema for k, v in KINDS.items()},
        tools=tool_names(KINDS),
        env={"ARR_KEY": "fake-api-key-0000"},
        create_credentials=True,
    )
    db = Database(tmp_path / "mcparr.db")
    db.confirm_binding("env:ARR_KEY", "http://192.0.2.10:8989")
    return McpService(
        runtime=runtime,
        kinds=KINDS,
        db=db,
        health=Health(),
        transport=httpx.MockTransport(handler),
    )


async def ask_queue(service: Any, arguments: dict[str, Any]) -> Any:
    import mcp_types as types
    from mcp import Client

    async with Client(
        service.server, mode="legacy", client_info=types.Implementation(name="t", version="1")
    ) as client:
        return await client.call_tool("sonarr_queue", arguments)


async def test_a_filter_unreadable_rows_and_a_cut_are_each_said_and_each_right(
    tmp_path: Any,
) -> None:
    service = serve_sonarr_queue(tmp_path, mine=100, other=30, unreadable=3)
    got = await ask_queue(service, {"series_id": 7, "limit": 100})
    assert not got.is_error
    data = got.structured_content
    shown = len(data["items"])
    assert 0 < shown < 100  # cut to fit a client
    # The filter: the count is of series 7 only, not the 130 queued (or the 133 sent).
    assert data["total"] == 100
    # The cut: more than is shown, and said so.
    assert (data["returned"], data["truncated"]) == (shown, True)
    # The unreadable rows: counted once, and not part of the total.
    assert data["left_out"] == 3
    # What the filter takes away: told as the app counted it, with no counts of rows not read.
    assert data["unmatched"]["count"] == 4
    assert (data["known_total"], data["unknown_total"]) == (None, None)
    text = got.content[0].text
    assert text.startswith("Left out: 3 rows of the app's answer could not be read")
    assert f"{100 - shown} more items not shown" in text
    assert f"Ask with offset={shown} to read on." in text
    # Following the sentence reads every row of the series once, in order.
    seen = [int(i["release"].split(">>")[1][:3]) for i in data["items"]]
    while len(seen) < 100:
        page = await ask_queue(service, {"series_id": 7, "limit": 100, "offset": len(seen)})
        assert not page.is_error
        more = [int(i["release"].split(">>")[1][:3]) for i in page.structured_content["items"]]
        assert more[0] == len(seen)
        seen.extend(more)
    assert seen == list(range(100))


async def test_a_queue_is_read_on_with_offset_and_its_limits_are_declared(tmp_path: Any) -> None:
    for kind, name, narrows in (
        (SONARR, "sonarr_queue", ("series_id", "episode_id", "season")),
        (RADARR, "radarr_queue", ("movie_id",)),
        (LIDARR, "lidarr_queue", ("artist_id", "album_id")),
    ):
        model = tool(kind, name).input_model
        assert model.narrows == narrows
        assert model.pages_by == "offset"
        assert set(narrows) <= set(model.model_fields)
    rows = [radarr_row(n) for n in range(1, 6)]
    answers = {"/api/v3/queue": queue(rows)}
    page, _ = await call(RADARR, "radarr_queue", answers, {"limit": 2, "offset": 2})
    data = page.model_dump()
    assert [i["movie_id"] for i in data["items"]] == [3, 4]
    assert (data["total"], data["offset"], data["truncated"]) == (5, 2, True)
    assert "(items 3 to 4)" in page.text()
    last, _ = await call(RADARR, "radarr_queue", answers, {"limit": 2, "offset": 4})
    assert (last.model_dump()["truncated"], last.model_dump()["returned"]) == (False, 1)
    first, _ = await call(RADARR, "radarr_queue", answers, {"limit": 2})
    assert "offset" not in first.model_dump()


async def test_an_episode_with_a_problem_is_not_the_one_cut_without_a_word() -> None:
    many = []
    for n in range(1, 101):
        one = episode(n, False)
        one["title"] = "\u2603" * 250
        many.append(one)
    last = sonarr_row(7, 700 + 100, trackedDownloadStatus="warning")
    fine_hidden = sonarr_row(7, 700 + 99, trackedDownloadStatus="ok", errorMessage=None)
    fine = sonarr_row(7, 700 + 1, trackedDownloadStatus="ok", errorMessage=None)
    answers = {
        "/api/v3/series/7": SERIES,
        "/api/v3/episode": many,
        "/api/v3/queue": queue([fine, fine_hidden, last]),
    }
    output, _ = await call(
        SONARR, "sonarr_item", answers, {"id": 7, "episodes": True, "limit": 100}
    )
    page = output.model_dump()["season_episodes"]
    assert 0 < page["returned"] < 100
    # The one that needs a look is among those not shown, and is named, with where to read on.
    assert page["problems_not_shown"] == [800]
    assert "episode ids 800" in page["queue_note"]
    assert f"offset={page['returned']}" in page["queue_note"]
    # The one that is fine and not shown is not named; and nothing is said when nothing is cut.
    few, _ = await call(
        SONARR,
        "sonarr_item",
        {**answers, "/api/v3/episode": many[:3]},
        {"id": 7, "episodes": True},
    )
    assert "problems_not_shown" not in few.model_dump()["season_episodes"]


async def test_each_queue_says_where_its_page_starts() -> None:
    cases = (
        (SONARR, "sonarr_queue", "/api/v3/queue", [sonarr_row(7, n) for n in range(1, 5)]),
        (RADARR, "radarr_queue", "/api/v3/queue", [radarr_row(n) for n in range(1, 5)]),
        (LIDARR, "lidarr_queue", "/api/v1/queue", [lidarr_row(1, n) for n in range(1, 5)]),
    )
    for kind, name, path, rows in cases:
        output, _ = await call(kind, name, {path: queue(rows)}, {"limit": 2, "offset": 1})
        data = output.model_dump()
        assert (data["offset"], data["returned"], data["total"]) == (1, 2, 4)
        assert "(items 2 to 3)" in output.text()


async def test_a_queue_longer_than_what_is_read_says_where_the_rest_can_be_reached() -> None:
    cases = (
        (
            SONARR,
            "sonarr_queue",
            "/api/v3/queue",
            [sonarr_row(7, n) for n in range(1, 6)],
            "series_id",
        ),
        (RADARR, "radarr_queue", "/api/v3/queue", [radarr_row(n) for n in range(1, 6)], "movie_id"),
        (
            LIDARR,
            "lidarr_queue",
            "/api/v1/queue",
            [lidarr_row(1, n) for n in range(1, 6)],
            "artist_id",
        ),
    )
    for kind, name, path, rows, native in cases:
        answers = {path: queue(rows, total=8)}
        # The page at the end of what was read: more rows are counted, none is within reach.
        end, _ = await call(kind, name, answers, {"limit": 2, "offset": 4})
        data = end.model_dump()
        assert (data["returned"], data["total"]) == (1, 8)
        assert data["note"] == (
            "MCParr reads the first 5 rows of the queue. The other 3 can be reached with "
            f"`{native}`, except any the app has matched to no {native.removesuffix('_id')}."
        )
        assert data["note"] in end.text()
        past, _ = await call(kind, name, answers, {"limit": 2, "offset": 5})
        assert past.model_dump()["returned"] == 0
        assert "can be reached with" in past.model_dump()["note"]
        # Nothing is said of a queue that was read whole.
        whole_one, _ = await call(kind, name, {path: queue(rows)}, {"limit": 2, "offset": 4})
        assert "note" not in whole_one.model_dump()


async def test_the_last_page_of_each_queue_is_not_truncated_and_the_one_before_is() -> None:
    cases = (
        (SONARR, "sonarr_queue", "/api/v3/queue", [sonarr_row(7, n) for n in range(1, 5)]),
        (RADARR, "radarr_queue", "/api/v3/queue", [radarr_row(n) for n in range(1, 5)]),
        (LIDARR, "lidarr_queue", "/api/v1/queue", [lidarr_row(1, n) for n in range(1, 5)]),
    )
    for kind, name, path, rows in cases:
        answers = {path: queue(rows)}
        middle, _ = await call(kind, name, answers, {"limit": 2, "offset": 1})
        assert middle.model_dump()["truncated"] is True
        last, _ = await call(kind, name, answers, {"limit": 2, "offset": 2})
        assert (last.model_dump()["returned"], last.model_dump()["truncated"]) == (2, False)
        past, _ = await call(kind, name, answers, {"limit": 2, "offset": 4})
        assert (past.model_dump()["returned"], past.model_dump()["truncated"]) == (0, False)


def test_every_queue_says_a_queue_can_change_between_pages() -> None:
    for kind, name in (
        (SONARR, "sonarr_queue"),
        (RADARR, "radarr_queue"),
        (LIDARR, "lidarr_queue"),
    ):
        description = tool(kind, name).description
        assert "a row may be missed or come twice" in description
        assert "first 500 rows" in description
