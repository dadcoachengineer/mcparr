"""Bazarr (subtitles) and Maintainerr (what will be deleted)."""

from __future__ import annotations

from typing import Any

import httpx

from scenarios.apps_base import ok, route
from scenarios.world import NOW, Subtitle, World, iso

_CODES = {"English": "en", "French": "fr"}


def _language(name: str) -> dict[str, Any]:
    return {
        "name": name,
        "code2": _CODES[name],
        "code3": _CODES[name],
        "forced": False,
        "hi": False,
    }


def _names(world: World, subtitle: Subtitle) -> dict[str, Any]:
    title = world.title(subtitle.title)
    if subtitle.episode is None:
        return {"title": title.name}
    season, number = subtitle.episode
    return {
        "seriesTitle": title.name,
        "episodeTitle": f"Chapter {number}",
        "episode_number": f"{season}x{number}",
    }


def bazarr(world: World, request: httpx.Request) -> httpx.Response:
    if "x-api-key" not in request.headers:
        return httpx.Response(401, json={"message": "Unauthorized"})

    def wanted(episodes: bool) -> httpx.Response:
        rows = [
            {**_names(world, s), "missing_subtitles": [_language(s.language)]}
            for s in world.subtitles_missing
            if (s.episode is not None) is episodes
        ]
        return ok({"data": rows, "total": len(rows)})

    def history(episodes: bool) -> httpx.Response:
        rows = [
            {
                **_names(world, s),
                "timestamp": "2 days ago",
                "parsed_timestamp": "12/22/26 12:00:00",
                "action": 1,
                "description": f"{s.language} subtitles downloaded.",
                "language": _language(s.language),
                "provider": s.provider,
                "score": "90%",
                "upgradable": s.upgradable,
            }
            for s in world.subtitles_found
            if (s.episode is not None) is episodes
        ]
        return ok({"data": rows, "total": len(rows)})

    return route(
        request,
        {
            "/api/system/health": lambda: ok({"data": []}),
            "/api/episodes/wanted": lambda: wanted(True),
            "/api/movies/wanted": lambda: wanted(False),
            "/api/episodes/history": lambda: history(True),
            "/api/movies/history": lambda: history(False),
        },
    )


def maintainerr(world: World, request: httpx.Request) -> httpx.Response:
    def collections() -> httpx.Response:
        if not world.leaving:
            return ok([])
        media = [
            {
                "tmdbId": world.title(item.title).tmdb,
                "tvdbId": world.title(item.title).tvdb,
                "mediaServerId": str(1000 + world.titles.index(world.title(item.title)) + 1),
                "addDate": iso(item.added),
                "isManual": False,
            }
            for item in world.leaving
        ]
        return ok(
            [
                {
                    "id": 4100,
                    "title": "Leaving soon",
                    "type": "movie",
                    "libraryId": "1",
                    "isActive": True,
                    "arrAction": 0,
                    "deleteAfterDays": world.leaving[0].days,
                    "addDate": iso(NOW),
                    "media": media,
                }
            ]
        )

    if request.url.path == "/api/settings/version":
        return httpx.Response(200, text="3.34.0")
    return route(request, {"/api/collections/overlay-data": collections})
