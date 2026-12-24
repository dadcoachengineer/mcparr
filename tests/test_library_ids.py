"""One title, followed from a play in Tracearr and a request in Seerr to the item in the media
server by an equal id (#498): the value one app gives is handed to ``plex_item``, ``jellyfin_item``
or ``emby_item`` as it is.

Each app is run on hand-built answers, through the same guarded client the server uses. Which id
means what is read from the apps' sources and is set out in ``docs/services.md``.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import httpx
import pytest
from kind_harness import call, dumped

from mcparr.kinds import mediabrowser as mb
from mcparr.kinds import plex as px
from mcparr.kinds import seerr as se
from mcparr.kinds import tracearr as tr
from mcparr.kinds.emby import EMBY
from mcparr.kinds.jellyfin import JELLYFIN
from mcparr.kinds.plex import PLEX
from mcparr.kinds.seerr import SEERR
from mcparr.kinds.tracearr import TRACEARR

pytestmark = pytest.mark.anyio

SERVER = "3a7c91d4-62b8-4f05-9e1a-d84b0c7f2e56"
TV_API = "/api/v2/public"
SEERR_LIST = "/api/v1/request"

# The same show and episode on each media server, as that server names them.
IDS = {
    "plex": ("4348", "4301"),
    "jellyfin": ("0000000000000000000000000000a3a3", "0000000000000000000000000000a2a2"),
    "emby": ("5002", "5000"),
}


def play(server_type: str, episode: str, show: str, *, matched: bool) -> dict[str, Any]:
    return {
        "id": "e5b20f68-1c49-47d3-8a6e-0f93d2b7c1a8",
        "server_id": SERVER,
        "server_name": "Harbor",
        "server_type": server_type,
        "media_type": "episode",
        "media_title": "The Fifth",
        "show_title": "Example Show",
        "season_number": 2,
        "episode_number": 5,
        "started_at": "2026-12-16T16:00:00.000Z",
        "duration_ms": 2_100_000,
        "percent_complete": 96.4,
        "watched": True,
        "tmdb_id": 1399 if matched else None,
        "tvdb_id": 81189 if matched else None,
        "imdb_id": None,
        "rating_key": episode,
        "parent_rating_key": "parent-season",
        "grandparent_rating_key": show,
        "user": {"id": SERVER, "username": "Example Viewer"},
    }


def request_of(server_type: str, show: str) -> dict[str, Any]:
    media: dict[str, Any] = {
        "id": 40,
        "mediaType": "tv",
        "tmdbId": 1399,
        "tvdbId": 81189,
        "status": 5,
        "status4k": 1,
        "ratingKey": show if server_type == "plex" else None,
        "jellyfinMediaId": show if server_type != "plex" else None,
    }
    return {
        "id": 11,
        "status": 2,
        "type": "tv",
        "is4k": False,
        "createdAt": "2026-12-01T10:00:00.000Z",
        "media": media,
        "seasons": [{"seasonNumber": 2}],
        "requestedBy": {"displayName": "Example Viewer"},
    }


def tracearr_answers(server_type: str, *, matched: bool = True) -> dict[str, Any]:
    episode, show = IDS[server_type]
    row = play(server_type, episode, show, matched=matched)
    return {
        f"{TV_API}/history": {"data": [row], "meta": {"nextCursor": None, "pageSize": 25}},
        f"{TV_API}/streams": {"data": [{**row, "state": "playing"}], "summary": {"total": 1}},
        f"{TV_API}/servers": {
            "data": [
                {
                    "server_id": SERVER,
                    "server_name": "Harbor",
                    "server_type": server_type,
                    "status": "up",
                    "historical": False,
                    "active_streams": 1,
                }
            ],
            "tracearr_version": "3.4.0",
        },
    }


def seerr_answers(server_type: str) -> dict[str, Any]:
    _, show = IDS[server_type]
    listing = {
        "pageInfo": {"results": 1},
        "results": [request_of(server_type, show)],
    }
    return {SEERR_LIST: listing}


def item_router(ids_param: str) -> Callable[[httpx.Request], httpx.Response]:
    def answer(request: httpx.Request) -> httpx.Response:
        wanted = request.url.params[ids_param]
        row = {"Name": "Example Show", "Id": wanted, "Type": "Series"}
        return httpx.Response(200, json={"Items": [row], "TotalRecordCount": 1})

    return answer


PLEX_ITEM = {
    "MediaContainer": {
        "size": 1,
        "Metadata": [{"ratingKey": "4301", "type": "show", "title": "Example Show"}],
    }
}


async def test_one_title_from_tracearr_and_seerr_to_jellyfin_by_an_equal_id() -> None:
    episode, show = IDS["jellyfin"]
    played, _ = await call(TRACEARR, "tracearr_history", tracearr_answers("jellyfin"))
    requested, _ = await call(SEERR, "seerr_requests", seerr_answers("jellyfin"), {"tmdb_id": 1399})
    assert isinstance(played, tr.History)
    assert isinstance(requested, se.Requests)
    [one], [wanted] = played.items, requested.requests
    # The show Tracearr's play belongs to is the show Seerr's request is for.
    assert one.grandparent_rating_key == wanted.jellyfin_media_id == show
    assert one.rating_key == episode
    assert one.server_type == "jellyfin"
    for item_id in (one.rating_key, one.grandparent_rating_key, wanted.jellyfin_media_id):
        assert item_id is not None
        item, context = await call(
            JELLYFIN,
            "jellyfin_item",
            {"/Items": item_router("ids")},
            {"item_id": item_id},
        )
        assert isinstance(item, mb.ItemDetail)
        assert context.sent[0].url.params["ids"] == item_id


async def test_one_title_from_tracearr_and_seerr_to_emby_by_an_equal_id() -> None:
    episode, show = IDS["emby"]
    played, _ = await call(TRACEARR, "tracearr_history", tracearr_answers("emby"))
    requested, _ = await call(SEERR, "seerr_requests", seerr_answers("emby"), {"tmdb_id": 1399})
    assert isinstance(played, tr.History)
    assert isinstance(requested, se.Requests)
    [one], [wanted] = played.items, requested.requests
    assert one.grandparent_rating_key == wanted.jellyfin_media_id == show
    assert one.rating_key == episode
    for item_id in (one.rating_key, wanted.jellyfin_media_id):
        assert item_id is not None
        item, context = await call(
            EMBY,
            "emby_item",
            {"/emby/Items": item_router("Ids")},
            {"item_id": item_id},
        )
        assert isinstance(item, mb.ItemDetail)
        assert context.sent[0].url.params["Ids"] == item_id


async def test_one_title_from_tracearr_and_seerr_to_plex_by_an_equal_id() -> None:
    episode, show = IDS["plex"]
    played, _ = await call(TRACEARR, "tracearr_history", tracearr_answers("plex"))
    requested, _ = await call(SEERR, "seerr_requests", seerr_answers("plex"), {"tmdb_id": 1399})
    assert isinstance(played, tr.History)
    assert isinstance(requested, se.Requests)
    [one], [wanted] = played.items, requested.requests
    # Both apps give the key as text: it is handed to plex_item as it is.
    assert isinstance(one.grandparent_rating_key, str)
    assert isinstance(wanted.rating_key, str)
    assert one.grandparent_rating_key == wanted.rating_key == show
    item, context = await call(
        PLEX,
        "plex_item",
        {f"/library/metadata/{show}": PLEX_ITEM, "/library/sections": {"MediaContainer": {}}},
        {"rating_key": wanted.rating_key},
    )
    assert isinstance(item, px.ItemDetail)
    assert context.sent[0].url.path == f"/library/metadata/{show}"
    assert one.rating_key == episode


async def test_a_play_tracearr_could_not_match_still_leads_to_the_item() -> None:
    played, _ = await call(
        TRACEARR, "tracearr_history", tracearr_answers("jellyfin", matched=False)
    )
    assert isinstance(played, tr.History)
    [one] = played.items
    assert (one.tmdb_id, one.tvdb_id, one.imdb_id) == (None, None, None)
    assert one.rating_key == IDS["jellyfin"][0]
    # And the history can be asked for by that id, with the server, to find its plays.
    _, context = await call(
        TRACEARR,
        "tracearr_history",
        tracearr_answers("jellyfin", matched=False),
        {"rating_key": one.rating_key, "server_id": one.server_id},
    )
    params = dict(context.sent[0].url.params)
    assert (params["rating_key"], params["server_id"]) == (one.rating_key, SERVER)


async def test_the_server_of_a_play_is_the_server_tracearr_status_names() -> None:
    played, _ = await call(TRACEARR, "tracearr_history", tracearr_answers("jellyfin"))
    status, _ = await call(TRACEARR, "tracearr_status", tracearr_answers("jellyfin"))
    streams, _ = await call(TRACEARR, "tracearr_streams", tracearr_answers("jellyfin"))
    assert isinstance(played, tr.History)
    assert isinstance(status, tr.Status)
    assert isinstance(streams, tr.Streams)
    assert played.items[0].server_id == status.servers[0].server_id == SERVER
    assert streams.sessions[0].server_id == SERVER
    assert status.servers[0].type == played.items[0].server_type == "jellyfin"


async def test_nothing_an_app_does_not_hold_is_invented() -> None:
    # Seerr has not found the media in a server yet: no id, and no guess from the TMDB id.
    unfound = request_of("plex", "x")
    unfound["media"] = {**unfound["media"], "ratingKey": None}
    listing = {"pageInfo": {"results": 1}, "results": [unfound]}
    output, _ = await call(SEERR, "seerr_requests", {SEERR_LIST: listing})
    assert isinstance(output, se.Requests)
    [only] = output.requests
    assert (only.rating_key, only.jellyfin_media_id) == (None, None)
    assert "1399" in dumped(output)
