"""Bazarr's request list (R1), its tools' projections (R4, R5) and their arguments (R3)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from kind_harness import FAKE_KEY, call, dumped, tool
from pydantic import ValidationError

from mcparr.kinds import KINDS
from mcparr.kinds.bazarr import BAZARR, REQUESTS
from mcparr.outbound.client import ServiceClient
from mcparr.outbound.rules import RequestNotAllowed
from mcparr.tools.registry import ToolError

pytestmark = pytest.mark.anyio

BASE = "http://192.0.2.10:6767"
LEAKY = "user@example.com 192.0.2.77 http://203.0.113.5/x?apikey=fake-api-key-6666"

HEALTH = {
    "data": [
        {"object": "/tv", "issue": "Root folder is not accessible"},
        {"object": f"Default {LEAKY}", "issue": f"Duplicate IDs; contact {LEAKY}"},
    ]
}
LANGUAGE = {"name": "English", "code2": "en", "code3": "eng", "forced": False, "hi": True}
EPISODES_WANTED: dict[str, Any] = {
    "total": 12,
    "data": [
        {
            "seriesTitle": "Example Show apikey=fake-secret-9999",
            "episode_number": "2x5",
            "episodeTitle": "The Fifth",
            "missing_subtitles": [LANGUAGE, {"name": "<b>bad</b>", "code2": "e n"}],
            "sonarrSeriesId": 7,
            "sonarrEpisodeId": 70,
            "sceneName": "Example.Show.S02E05.1080p.WEB-DL",
            "tags": ["fake-tag"],
            "seriesType": "standard",
        }
    ],
}
MOVIES_WANTED: dict[str, Any] = {
    "total": 1,
    "data": [{"title": "Example Film", "missing_subtitles": [LANGUAGE], "radarrId": 11}],
}
EPISODES_HISTORY: dict[str, Any] = {
    "total": 1,
    "data": [
        {
            "id": 1,
            "seriesTitle": "Example Show",
            "episode_number": "2x5",
            "episodeTitle": "The Fifth user@example.com",
            "timestamp": "2 hours ago",
            "parsed_timestamp": "12/16/26 08:00:00",
            "description": "English subtitles downloaded from opensubtitles with a score of 97%.",
            "language": LANGUAGE,
            "score": "97.5%",
            "action": 1,
            "provider": "opensubtitles",
            "upgradable": False,
            "subs_id": "fake-subtitle-id-0000",
            "subtitles_path": "/tv/Example Show/Season 2/x.en.srt",
            "video_path": "/tv/Example Show/Season 2/x.mkv",
            "external_subtitles": "/tv/Example Show/Season 2/x.en.srt",
            "matches": ["series", "season"],
        }
    ],
}


async def test_the_request_list_is_exactly_these_reads() -> None:
    assert {(r.method, r.path) for r in REQUESTS.rules} == {
        ("GET", "/api/system/health"),
        ("GET", "/api/episodes/wanted"),
        ("GET", "/api/movies/wanted"),
        ("GET", "/api/episodes/history"),
        ("GET", "/api/movies/history"),
    }
    assert KINDS["bazarr"] is BAZARR


@pytest.mark.parametrize(
    "path",
    [
        "/api/providers/episodes?episodeid=70",  # a manual search of the subtitle providers
        "/api/providers/movies?radarrid=11",
        "/api/system/status",  # asks Sonarr and Radarr as it answers
        "/api/system/settings",  # holds credentials
        "/api/system/logs",
        "/api/episodes/wanted?start=0&length=5&episodeid[]=70",
        "/api/episodes/history?start=0&episodeid=70",
        "/api/files/sonarr?path=/",
    ],
)
async def test_any_other_request_is_refused(path: str) -> None:
    with pytest.raises(RequestNotAllowed):
        REQUESTS.match(httpx.Request("GET", BASE + path))


async def test_status_is_the_redacted_fenced_health() -> None:
    output, context = await call(BAZARR, "bazarr_status", {"/api/system/health": HEALTH})
    [sent] = context.sent
    assert sent.headers["X-API-KEY"] == FAKE_KEY
    assert FAKE_KEY not in str(sent.url)
    issues = output.model_dump()["health"]
    assert (
        issues[0]["issue"] == "<<untrusted:bazarr.health.issue>>Root folder is not accessible<</>>"
    )
    assert issues[0]["object"] == "<<untrusted:bazarr.health.object>>/tv<</>>"
    assert issues[1]["object"].startswith("<<untrusted:bazarr.health.object>>Default ")
    body = dumped(output)
    for leaked in ("user@example.com", "192.0.2.77", "fake-api-key-6666"):
        assert leaked not in body


async def test_wanted_episodes_split_the_number_and_list_missing_languages() -> None:
    output, context = await call(
        BAZARR, "bazarr_wanted", {"/api/episodes/wanted": EPISODES_WANTED}, {"limit": 1}
    )
    assert dict(context.sent[0].url.params) == {"start": "0", "length": "1"}
    data = output.model_dump()
    assert (data["total"], data["returned"], data["truncated"]) == (12, 1, True)
    [item] = data["items"]
    assert (item["item"]["season"], item["item"]["episode"]) == (2, 5)
    assert item["item"]["series"].startswith("<<untrusted:bazarr.series.title>>Example Show ")
    assert item["item"]["title"] == "<<untrusted:bazarr.episode.title>>The Fifth<</>>"
    assert item["missing"][0] == {
        "name": "English",
        "code": "en",
        "forced": False,
        "hearing_impaired": True,
    }
    # A language with an odd name or code keeps neither.
    assert (item["missing"][1]["name"], item["missing"][1]["code"]) == (None, None)
    for leaked in ("Example.Show.S02E05", "fake-tag", "fake-secret-9999"):
        assert leaked not in dumped(output)


async def test_wanted_movies() -> None:
    output, context = await call(
        BAZARR, "bazarr_wanted", {"/api/movies/wanted": MOVIES_WANTED}, {"media": "movies"}
    )
    assert context.sent[0].url.path == "/api/movies/wanted"
    [item] = output.model_dump()["items"]
    assert item["item"]["title"] == "<<untrusted:bazarr.movie.title>>Example Film<</>>"
    assert item["item"]["series"] is None


async def test_history_drops_paths_and_subtitle_ids() -> None:
    output, _ = await call(BAZARR, "bazarr_history", {"/api/episodes/history": EPISODES_HISTORY})
    [event] = output.model_dump()["items"]
    assert (event["when"], event["time"], event["score"]) == (
        "2 hours ago",
        "12/16/26 08:00:00",
        "97.5%",
    )
    assert (event["provider"], event["action"], event["upgradable"]) == ("opensubtitles", 1, False)
    assert event["language"]["code"] == "en"
    assert event["item"]["title"].startswith("<<untrusted:bazarr.episode.title>>The Fifth ")
    assert event["description"].startswith("<<untrusted:bazarr.history.description>>English ")
    body = dumped(output)
    for leaked in ("/tv/", "fake-subtitle-id", "x.en.srt", "user@example.com"):
        assert leaked not in body


async def test_odd_history_values_are_dropped() -> None:
    odd = {
        "total": "x",
        "data": [
            {
                "episode_number": "S02E05",
                "timestamp": "<script>",
                "parsed_timestamp": "at noon <b>",
                "score": "high",
                "language": "en",
                "provider": "a/b",
            },
            7,
        ],
    }
    output, _ = await call(
        BAZARR, "bazarr_history", {"/api/movies/history": odd}, {"media": "movies"}
    )
    data = output.model_dump()
    assert data["total"] == 1
    [event] = data["items"]
    for key in ("when", "time", "score", "language", "provider"):
        assert event[key] is None, key


@pytest.mark.parametrize("arguments", [{"media": "series"}, {"limit": 0}, {"limit": 501}])
async def test_bad_arguments_are_refused(arguments: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        tool(BAZARR, "bazarr_wanted").input_model.model_validate_json(json.dumps(arguments))


async def test_a_wrong_shape_is_a_tool_error() -> None:
    with pytest.raises(ToolError, match="expected shape"):
        await call(BAZARR, "bazarr_wanted", {"/api/episodes/wanted": {"data": {}}})
    with pytest.raises(ToolError, match="expected shape"):
        await call(BAZARR, "bazarr_status", {"/api/system/health": []})


async def test_the_probe_reads_only_the_health_and_reports_no_version() -> None:
    sent: list[httpx.Request] = []

    def handle(request: httpx.Request) -> httpx.Response:
        sent.append(request)
        return httpx.Response(200, json={"data": []})

    client = ServiceClient("main", BASE, REQUESTS, transport=httpx.MockTransport(handle))
    assert BAZARR.probe is not None
    probe = await BAZARR.probe(client)
    await client.aclose()
    assert probe.version is None
    assert [r.url.path for r in sent] == ["/api/system/health"]
