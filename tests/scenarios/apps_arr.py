"""Sonarr, Radarr (two instances), Seerr, Prowlarr and autobrr, each answering from the world."""

from __future__ import annotations

import re
from datetime import datetime, timedelta
from typing import Any

import httpx

from scenarios.apps_base import missing, ok, page_of, route
from scenarios.apps_media import JELLYFIN, library_key
from scenarios.world import (
    HD,
    MUSIC,
    NOW,
    SECOND,
    TV,
    UHD,
    UNSEEN,
    Copy,
    Download,
    QueueItem,
    World,
    ago,
    iso,
)

GB = 10**9
SEASON = 2
# Sonarr's event codes, as the tool sends them.
EVENT_CODES = {"grabbed": "1", "downloadFolderImported": "3", "downloadFailed": "4"}


def _status(name: str, version: str) -> dict[str, Any]:
    return {
        "appName": name,
        "instanceName": name,
        "version": version,
        "branch": "main",
        "startTime": iso(ago(days=9)),
    }


def _health(world: World, instance: str) -> list[dict[str, Any]]:
    message = world.warnings.get(instance)
    if message is None:
        return []
    return [{"source": "IndexerStatusCheck", "type": "warning", "message": message}]


def _disks(world: World) -> list[dict[str, Any]]:
    return [
        {
            "path": disk.path,
            "label": disk.label,
            "freeSpace": (disk.total_gb - disk.used_gb) * GB,
            "totalSpace": disk.total_gb * GB,
        }
        for disk in world.disks
    ]


def _roots(world: World, name: str) -> list[dict[str, Any]]:
    media = world.disks[0]
    return [
        {
            "id": 1,
            "path": f"/media/{name}",
            "accessible": True,
            "freeSpace": (media.total_gb - media.used_gb) * GB,
        }
    ]


def _download_for(world: World, release: str) -> Download | None:
    return next((d for d in world.downloads if d.release == release), None)


def _hash_of(world: World, release: str) -> str:
    found = _download_for(world, release)
    return found.hash.upper() if found else ""


def _paged(request: httpx.Request, records: list[Any]) -> httpx.Response:
    return ok(
        {
            "page": int(request.url.params.get("page", "1")),
            "pageSize": int(request.url.params.get("pageSize", "10")),
            "totalRecords": len(records),
            "records": page_of(request, records),
        }
    )


def _estimate(item: QueueItem, download: Any) -> dict[str, Any]:
    """Only a download that is moving has a time left: the arrs send none for the others."""
    if item.state != "downloading" or download is None:
        return {}
    hours_left = max(download.size_gb * (1 - download.progress), 0.1)
    return {"estimatedCompletionTime": iso(NOW + timedelta(hours=hours_left))}


def _queue_status(world: World, kind_instance: str, request: httpx.Request) -> httpx.Response:
    """The app's own count of queued downloads it cannot match to a title."""
    lost = sum(1 for q in world.queue if q.instance == kind_instance and q.unmatched)
    return ok(
        {
            "totalCount": sum(1 for q in world.queue if q.instance == kind_instance),
            "unknownCount": lost,
        }
    )


def _queue_record(world: World, item: QueueItem, shape: dict[str, Any]) -> dict[str, Any]:
    download = _download_for(world, item.release)
    size = int((download.size_gb if download else 1.0) * GB)
    done = download.progress if download else 1.0
    return {
        "title": item.release,
        "status": "downloading" if item.state == "downloading" else "completed",
        "trackedDownloadStatus": "warning" if item.state == "importBlocked" else "ok",
        "trackedDownloadState": item.state,
        "protocol": "usenet" if item.client in ("SABnzbd", "NZBGet") else "torrent",
        "size": size,
        "sizeleft": int(size * (1 - done)),
        "added": iso(download.added) if download else iso(ago(hours=1)),
        "quality": {"quality": {"name": "WEBDL-1080p"}},
        "downloadClient": item.client,
        "indexer": "Example Indexer",
        "downloadId": item.download_hash.upper(),
        **_estimate(item, download),
        "statusMessages": [{"title": item.release, "messages": [item.message]}]
        if item.message
        else [],
        **shape,
    }


# --- Sonarr ---------------------------------------------------------------------------------------


def _air(episode: int) -> datetime:
    return NOW + timedelta(days=4) if episode == 6 else ago(days=7 * (5 - episode) + 1.5)


def _show_copies(world: World) -> list[Copy]:
    return [c for c in world.copies if c.instance == TV]


# A file that Tdarr transcoded ends differently in the arr, which stored the file it imported.
IMPORTED_AS = {UNSEEN: "avi", "copper": "mp4"}


def _resolution(quality: str) -> int:
    """Radarr's own number for a quality name: Remux-2160p is 2160."""
    found = re.search(r"(\d{3,4})p", quality)
    return int(found.group(1)) if found else 0


def _movie_file(world: World, copy: Any) -> dict[str, Any]:
    title = world.title(copy.title)
    ending = IMPORTED_AS.get(copy.title, "mkv")
    return {
        "relativePath": f"{title.name} ({title.year}) {copy.quality}.{ending}",
        "size": int(copy.size_gb * GB),
        "quality": {"quality": {"name": copy.quality, "resolution": _resolution(copy.quality)}},
    }


def _episode_file(world: World, copy: Any) -> dict[str, Any]:
    title = world.title(copy.title)
    season, number = copy.episode
    name = f"{title.name} - S{season:02d}E{number:02d} - Chapter {number} {copy.quality}.mkv"
    return {
        "relativePath": f"Season {season}/{name}",
        "size": int(copy.size_gb * GB),
        "quality": {"quality": {"name": copy.quality}},
    }


def _series(world: World) -> list[dict[str, Any]]:
    out = []
    for key in dict.fromkeys(c.title for c in _show_copies(world)):
        title = world.title(key)
        copies = [c for c in _show_copies(world) if c.title == key]
        files = [c for c in copies if c.imported is not None]
        out.append(
            {
                "id": copies[0].arr_id,
                "title": title.name,
                "sortTitle": title.name.lower(),
                "year": title.year,
                "status": "continuing",
                "monitored": True,
                "tags": [],
                "tvdbId": title.tvdb,
                "tmdbId": title.tmdb,
                "imdbId": title.imdb,
                "path": f"/media/tv/{title.name}",
                "added": iso(ago(days=60)),
                "statistics": {
                    "seasonCount": 2,
                    "episodeCount": 16,
                    "episodeFileCount": 10 + len(files),
                    # Two more that have not aired yet.
                    "totalEpisodeCount": 18,
                    "sizeOnDisk": int((10 * 2.4 + 2.4 * len(files)) * GB),
                },
            }
        )
    return out


def _episodes(world: World) -> list[dict[str, Any]]:
    series = _series(world)
    if not series:
        return []
    shown = series[0]
    out = []
    for number in range(1, 7):
        copy = next((c for c in _show_copies(world) if c.episode == (SEASON, number)), None)
        out.append(
            {
                "id": 1000 + SEASON * 100 + number,
                "seriesId": shown["id"],
                "seasonNumber": SEASON,
                "episodeNumber": number,
                "title": f"Chapter {number}",
                "airDateUtc": iso(_air(number)),
                "hasFile": bool(copy and copy.imported is not None),
                "episodeFile": _episode_file(world, copy) if copy and copy.imported else None,
                "monitored": copy.monitored if copy else True,
                "series": shown,
            }
        )
    return out


def _episode_of(world: World, episode: tuple[int, int] | None) -> dict[str, Any]:
    found = [e for e in _episodes(world) if (e["seasonNumber"], e["episodeNumber"]) == episode]
    return found[0] if found else {}


def _sonarr_history(world: World) -> list[dict[str, Any]]:
    series = _series(world)
    events: list[tuple[datetime, dict[str, Any]]] = []
    for grab in world.grabs:
        if grab.instance != TV:
            continue
        events.append(
            (
                grab.when,
                {
                    "date": iso(grab.when),
                    "eventType": "grabbed",
                    "sourceTitle": grab.release,
                    "quality": {"quality": {"name": "WEBDL-1080p"}},
                    "downloadId": _hash_of(world, grab.release),
                    "series": series[0],
                    "seriesId": series[0]["id"],
                    "episode": _episode_of(world, grab.episode),
                },
            )
        )
    for copy in _show_copies(world):
        if copy.imported is not None and copy.episode is not None:
            grabbed = next((g for g in world.grabs if g.episode == copy.episode), None)
            events.append(
                (
                    copy.imported,
                    {
                        "date": iso(copy.imported),
                        "eventType": "downloadFolderImported",
                        "sourceTitle": grabbed.release if grabbed else f"Chapter {copy.episode[1]}",
                        "quality": {"quality": {"name": copy.quality}},
                        "downloadId": _hash_of(world, grabbed.release) if grabbed else "",
                        "series": series[0],
                        "seriesId": series[0]["id"],
                        "episode": _episode_of(world, copy.episode),
                    },
                )
            )
    for failure in world.failures:
        if failure.instance != TV:
            continue
        events.append(
            (
                failure.when,
                {
                    "date": iso(failure.when),
                    "eventType": "downloadFailed",
                    "sourceTitle": failure.release,
                    "quality": {"quality": {"name": "WEBDL-1080p"}},
                    "downloadId": failure.download_hash.upper(),
                    "data": {"message": failure.message, "indexer": "Example Indexer"},
                    "series": series[0],
                    "seriesId": series[0]["id"],
                    "episodeId": _episode_of(world, failure.episode).get("id"),
                    "episode": _episode_of(world, failure.episode),
                },
            )
        )
    return [e for _, e in sorted(events, key=lambda pair: pair[0], reverse=True)]


def _only(records: list[dict[str, Any]], request: httpx.Request) -> list[dict[str, Any]]:
    code = request.url.params.get("eventType")
    if code is not None:
        names = {v: k for k, v in EVENT_CODES.items()}
        records = [r for r in records if r["eventType"] == names.get(code)]
    return records


def sonarr(world: World, request: httpx.Request) -> httpx.Response:
    path = request.url.path
    if path.startswith("/api/v3/series/"):
        wanted = int(path.rsplit("/", 1)[1])
        found = [s for s in _series(world) if s["id"] == wanted]
        return ok(found[0]) if found else missing()
    shape = {"series": (_series(world) or [{}])[0]}

    def season() -> httpx.Response:
        params = request.url.params
        return ok(
            [
                e
                for e in _episodes(world)
                if str(e["seriesId"]) == params.get("seriesId")
                and params.get("seasonNumber", str(e["seasonNumber"])) == str(e["seasonNumber"])
            ]
        )

    def queue() -> httpx.Response:
        params = request.url.params
        records = []
        for i in world.queue:
            if i.instance != TV:
                continue
            if i.unmatched:
                if params.get("includeUnknownSeriesItems") == "true" and "seriesIds" not in params:
                    records.append(_queue_record(world, i, {}))
                continue
            episode = _episode_of(world, i.episode)
            if "seriesIds" in params and params["seriesIds"] != str(shape["series"].get("id")):
                continue
            records.append(
                _queue_record(
                    world,
                    i,
                    {
                        **shape,
                        "seriesId": shape["series"].get("id"),
                        "episodeId": episode.get("id"),
                        "episode": episode,
                    },
                )
            )
        return _paged(request, records)

    def missing_episodes() -> httpx.Response:
        records = [
            e
            for e in _episodes(world)
            if not e["hasFile"] and e["monitored"] and e["airDateUtc"] <= iso(NOW)
        ]
        return _paged(request, records)

    def calendar() -> httpx.Response:
        start, end = request.url.params.get("start", ""), request.url.params.get("end", "~")
        return ok(
            [e for e in _episodes(world) if e["monitored"] and start <= e["airDateUtc"] <= end]
        )

    return route(
        request,
        {
            "/api/v3/system/status": lambda: ok(_status("Sonarr", "4.0.20.3014")),
            "/api/v3/health": lambda: ok(_health(world, TV)),
            "/api/v3/queue": queue,
            "/api/v3/queue/status": lambda: _queue_status(world, TV, request),
            "/api/v3/history": lambda: _paged(request, _only(_sonarr_history(world), request)),
            "/api/v3/wanted/missing": missing_episodes,
            "/api/v3/calendar": calendar,
            "/api/v3/episode": season,
            "/api/v3/diskspace": lambda: ok(_disks(world)),
            "/api/v3/rootfolder": lambda: ok(_roots(world, "tv")),
            "/api/v3/series": lambda: ok(_series(world)),
        },
    )


# --- Radarr ---------------------------------------------------------------------------------------


def _movies(world: World, instance: str) -> list[dict[str, Any]]:
    out = []
    for copy in world.copies:
        if copy.instance != instance or copy.episode is not None:
            continue
        title = world.title(copy.title)
        out.append(
            {
                "id": copy.arr_id,
                "title": title.name,
                "sortTitle": title.name.lower(),
                "year": title.year,
                "status": "released",
                "monitored": copy.monitored,
                "hasFile": copy.imported is not None,
                "isAvailable": True,
                "tags": [],
                "tmdbId": title.tmdb,
                "imdbId": title.imdb,
                "sizeOnDisk": int(copy.size_gb * GB) if copy.imported else 0,
                "path": f"/media/movies/{title.name}",
                "added": iso(ago(days=90)),
                "movieFile": _movie_file(world, copy) if copy.imported else None,
            }
        )
    return out


def _quality_of(world: World, title: str, instance: str) -> str:
    found = [c.quality for c in world.copies if c.title == title and c.instance == instance]
    return found[0] if found else "Unknown"


def _radarr_history(world: World, instance: str) -> list[dict[str, Any]]:
    movies = {m["tmdbId"]: m for m in _movies(world, instance)}
    events: list[tuple[datetime, dict[str, Any]]] = []
    for grab in world.grabs:
        movie = movies.get(world.title(grab.title).tmdb)
        if grab.instance != instance or movie is None:
            continue
        events.append(
            (
                grab.when,
                {
                    "date": iso(grab.when),
                    "eventType": "grabbed",
                    "sourceTitle": grab.release,
                    "movie": movie,
                    "movieId": movie["id"],
                    "quality": {"quality": {"name": _quality_of(world, grab.title, instance)}},
                    "downloadId": _hash_of(world, grab.release),
                },
            )
        )
    for copy in world.copies:
        movie = movies.get(world.title(copy.title).tmdb)
        if copy.instance == instance and copy.imported is not None and movie is not None:
            events.append(
                (
                    copy.imported,
                    {
                        "date": iso(copy.imported),
                        "eventType": "downloadFolderImported",
                        "sourceTitle": world.title(copy.title).release,
                        "movie": movie,
                        "movieId": movie["id"],
                        "quality": {"quality": {"name": copy.quality}},
                    },
                )
            )
    for failure in world.failures:
        movie = movies.get(world.title(failure.title).tmdb)
        if failure.instance != instance or movie is None:
            continue
        events.append(
            (
                failure.when,
                {
                    "date": iso(failure.when),
                    "eventType": "downloadFailed",
                    "sourceTitle": failure.release,
                    "movie": movie,
                    "movieId": movie["id"],
                    "quality": {"quality": {"name": _quality_of(world, failure.title, instance)}},
                    "downloadId": failure.download_hash.upper(),
                    "data": {"message": failure.message, "indexer": "Example Indexer"},
                },
            )
        )
    return [e for _, e in sorted(events, key=lambda pair: pair[0], reverse=True)]


def radarr(instance: str, version: str):  # type: ignore[no-untyped-def]
    def handle(world: World, request: httpx.Request) -> httpx.Response:
        path = request.url.path
        movies = _movies(world, instance)
        if path.startswith("/api/v3/movie/"):
            wanted = int(path.rsplit("/", 1)[1])
            found = [m for m in movies if m["id"] == wanted]
            return ok(found[0]) if found else missing()
        by_tmdb = {m["tmdbId"]: m for m in movies}

        def queue() -> httpx.Response:
            params = request.url.params
            records = []
            for item in world.queue:
                if item.instance != instance:
                    continue
                if item.unmatched:
                    if (
                        params.get("includeUnknownMovieItems") == "true"
                        and "movieIds" not in params
                    ):
                        records.append(_queue_record(world, item, {}))
                    continue
                movie = by_tmdb.get(world.title(item.title).tmdb, {})
                if "movieIds" in params and params["movieIds"] != str(movie.get("id")):
                    continue
                records.append(
                    _queue_record(world, item, {"movie": movie, "movieId": movie.get("id")})
                )
            return _paged(request, records)

        def wanted_movies() -> httpx.Response:
            records = [m for m in movies if m["monitored"] and not m["hasFile"]]
            return _paged(request, records)

        history = _only(_radarr_history(world, instance), request)
        ids = request.url.params.get("movieIds")
        if ids is not None:
            history = [h for h in history if str(h["movie"]["id"]) == ids]
        return route(
            request,
            {
                "/api/v3/system/status": lambda: ok(_status("Radarr", version)),
                "/api/v3/health": lambda: ok(_health(world, instance)),
                "/api/v3/queue": queue,
                "/api/v3/queue/status": lambda: _queue_status(world, instance, request),
                "/api/v3/history": lambda: _paged(request, history),
                "/api/v3/wanted/missing": wanted_movies,
                "/api/v3/calendar": lambda: ok([]),
                "/api/v3/diskspace": lambda: ok(_disks(world)),
                "/api/v3/rootfolder": lambda: ok(_roots(world, "movies")),
                "/api/v3/movie": lambda: ok(movies),
            },
        )

    return handle


# --- Lidarr ---------------------------------------------------------------------------------------

ARTIST = {"id": 7, "name": "The Example Band", "mbid": "0b8d1b3e-6f0e-4a55-9c1d-3f0a1b2c3d4e"}


def _albums(world: World) -> list[dict[str, Any]]:
    out = []
    for title in world.titles:
        if title.kind != "album":
            continue
        copy = next((c for c in world.copies if c.title == title.key and c.instance == MUSIC), None)
        have = copy is not None and copy.imported is not None
        out.append(
            {
                "id": copy.arr_id if copy else 71,
                "artistId": ARTIST["id"],
                "title": title.name,
                "albumType": "Album",
                "releaseDate": iso(ago(days=9)) if title.key == SECOND else "2024-03-01T00:00:00Z",
                "monitored": True,
                "lastSearchTime": iso(ago(days=2))
                if title.key in world.searched
                else None
                if title.key == SECOND
                else iso(ago(days=9)),
                "statistics": {
                    "trackFileCount": 10 if have else 0,
                    "trackCount": 10,
                    "sizeOnDisk": int(copy.size_gb * GB) if have and copy else 0,
                },
            }
        )
    return out


def _artist(world: World) -> dict[str, Any]:
    albums = _albums(world)
    return {
        "id": ARTIST["id"],
        "artistName": ARTIST["name"],
        "status": "continuing",
        "monitored": True,
        "foreignArtistId": ARTIST["mbid"],
        "tags": [],
        "added": iso(ago(days=90)),
        "path": f"/media/music/{ARTIST['name']}",
        "statistics": {
            "albumCount": len(albums),
            "trackFileCount": sum(a["statistics"]["trackFileCount"] for a in albums),
            "trackCount": sum(a["statistics"]["trackCount"] for a in albums),
            "totalTrackCount": sum(a["statistics"]["trackCount"] for a in albums),
            "sizeOnDisk": sum(a["statistics"]["sizeOnDisk"] for a in albums),
        },
    }


def _lidarr_history(world: World) -> list[dict[str, Any]]:
    artist = _artist(world)
    albums = {a["title"]: a for a in _albums(world)}
    events: list[tuple[datetime, dict[str, Any]]] = []
    for grab in world.grabs:
        if grab.instance != MUSIC:
            continue
        album = albums[world.title(grab.title).name]
        events.append(
            (
                grab.when,
                {
                    "date": iso(grab.when),
                    "eventType": "grabbed",
                    "sourceTitle": grab.release,
                    "artistId": artist["id"],
                    "albumId": album["id"],
                    "artist": artist,
                    "album": album,
                    "quality": {"quality": {"name": "FLAC"}},
                    "downloadId": _hash_of(world, grab.release),
                },
            )
        )
    for copy in world.copies:
        if copy.instance == MUSIC and copy.imported is not None:
            album = albums[world.title(copy.title).name]
            events.append(
                (
                    copy.imported,
                    {
                        "date": iso(copy.imported),
                        "eventType": "downloadFolderImported",
                        "sourceTitle": world.title(copy.title).release,
                        "artistId": artist["id"],
                        "albumId": album["id"],
                        "artist": artist,
                        "album": album,
                        "quality": {"quality": {"name": copy.quality}},
                    },
                )
            )
    return [e for _, e in sorted(events, key=lambda pair: pair[0], reverse=True)]


def lidarr(world: World, request: httpx.Request) -> httpx.Response:
    path = request.url.path
    artist = _artist(world)
    albums = _albums(world)
    if path.startswith("/api/v1/artist/"):
        return ok(artist) if path.rsplit("/", 1)[1] == str(artist["id"]) else missing()

    def queue() -> httpx.Response:
        records = []
        for item in world.queue:
            if item.instance != MUSIC:
                continue
            album = next(a for a in albums if a["title"] == world.title(item.title).name)
            shape = {"artistId": artist["id"], "albumId": album["id"], "artist": artist}
            flac = {"quality": {"quality": {"name": "FLAC"}}}
            records.append(_queue_record(world, item, {**shape, "album": album, **flac}))
        return _paged(request, records)

    def wanted() -> httpx.Response:
        rows = [
            {**a, "artist": artist}
            for a in albums
            if a["monitored"] and not a["statistics"]["trackFileCount"]
        ]
        return _paged(request, rows)

    history = _lidarr_history(world)
    wanted_artist = request.url.params.get("artistIds")
    if wanted_artist is not None:
        history = [h for h in history if str(h["artistId"]) == wanted_artist]
    return route(
        request,
        {
            "/api/v1/system/status": lambda: ok(_status("Lidarr", "2.9.6.4552")),
            "/api/v1/health": lambda: ok(_health(world, "music")),
            "/api/v1/queue": queue,
            "/api/v1/queue/status": lambda: _queue_status(world, MUSIC, request),
            "/api/v1/history": lambda: _paged(request, _only(history, request)),
            "/api/v1/wanted/missing": wanted,
            "/api/v1/calendar": lambda: ok([]),
            "/api/v1/diskspace": lambda: ok(_disks(world)),
            "/api/v1/rootfolder": lambda: ok(_roots(world, "music")),
            "/api/v1/artist": lambda: ok([artist]),
            "/api/v1/album": lambda: ok(
                [
                    {
                        **a,
                        "foreignAlbumId": ARTIST["mbid"],
                        "artist": {
                            "id": artist["id"],
                            "artistName": ARTIST["name"],
                            "foreignArtistId": ARTIST["mbid"],
                        },
                    }
                    for a in albums
                ]
            ),
        },
    )


# --- Seerr ----------------------------------------------------------------------------------------

_REQUEST_STATUS = {"pending": 1, "approved": 2, "declined": 3, "available": 2}
_MEDIA_STATUS = {"pending": 2, "approved": 3, "declined": 1, "available": 5}


def _library_keys(world: World, request: Any) -> dict[str, Any]:
    """The ids Plex and Jellyfin give the requested title, which Seerr keeps once it is there."""
    if request.status != "available":
        return {}
    plex = library_key(world, "plex", request.title)
    jellyfin = library_key(world, "jellyfin", request.title)
    has_jellyfin = world.title(request.title).key in JELLYFIN.only
    return {
        "ratingKey": plex,
        "ratingKey4k": plex if request.is4k else None,
        "jellyfinMediaId": jellyfin if has_jellyfin else None,
        "jellyfinMediaId4k": jellyfin if has_jellyfin and request.is4k else None,
    }


def _user(world: World, person: Any) -> dict[str, Any]:
    local = person.key in world.local_requesters
    return {
        "id": 1 + world.people.index(person),
        "displayName": person.seerr,
        "email": person.email,
        "plexUsername": None if local else person.plex,
        "plexId": None if local else person.plex_id,
        "userType": 2 if local else 1,
    }


def _requests(world: World) -> list[dict[str, Any]]:
    out = []
    for request in world.requests:
        title = world.title(request.title)
        person = world.person(request.person)
        user = _user(world, person)
        out.append(
            {
                "id": request.id,
                "status": _REQUEST_STATUS[request.status],
                "type": "tv" if title.kind == "show" else "movie",
                "is4k": request.is4k,
                "createdAt": iso(request.created),
                "updatedAt": iso(request.created),
                "media": {
                    "id": request.id,
                    "mediaType": "tv" if title.kind == "show" else "movie",
                    "tmdbId": title.tmdb,
                    "tvdbId": title.tvdb,
                    "imdbId": title.imdb,
                    "status": 3
                    if request.is4k and request.status == "approved"
                    else _MEDIA_STATUS[request.status],
                    "status4k": 5 if request.is4k and request.status == "available" else 1,
                    **_library_keys(world, request),
                },
                "seasons": [{"id": 1, "seasonNumber": 1, "status": 1}]
                if title.kind == "show"
                else [],
                "requestedBy": user,
            }
        )
    return out


def seerr(world: World, request: httpx.Request) -> httpx.Response:
    def listed() -> httpx.Response:
        rows = _requests(world)
        kind = request.url.params.get("mediaType")
        if kind in ("movie", "tv"):
            rows = [r for r in rows if r["type"] == kind]
        wanted = request.url.params.get("filter")
        here = _MEDIA_STATUS["available"]
        if wanted == "pending":
            rows = [r for r in rows if r["status"] == _REQUEST_STATUS["pending"]]
        elif wanted in ("approved", "processing"):
            rows = [
                r
                for r in rows
                if r["status"] == _REQUEST_STATUS["approved"] and r["media"]["status"] != here
            ]
        elif wanted == "available":
            rows = [r for r in rows if r["media"]["status"] == here]
        by = request.url.params.get("requestedBy")
        if by is not None:
            rows = [r for r in rows if r["requestedBy"]["id"] == int(by)]
        skip = int(request.url.params.get("skip", "0"))
        take = int(request.url.params.get("take", "10"))
        return ok(
            {
                "pageInfo": {"pages": 1, "pageSize": take, "results": len(rows), "page": 1},
                "results": rows[skip : skip + take],
            }
        )

    def counts() -> httpx.Response:
        rows = world.requests
        return ok(
            {
                "total": len(rows),
                "movie": sum(world.title(r.title).kind == "movie" for r in rows),
                "tv": sum(world.title(r.title).kind == "show" for r in rows),
                "pending": sum(r.status == "pending" for r in rows),
                "approved": sum(r.status == "approved" for r in rows),
                "declined": sum(r.status == "declined" for r in rows),
                "processing": 0,
                "available": sum(r.status == "available" for r in rows),
                "completed": sum(r.status == "available" for r in rows),
            }
        )

    def users() -> httpx.Response:
        found = [_user(world, person) for person in world.people]
        skip = int(request.url.params.get("skip", "0"))
        take = int(request.url.params.get("take", "10"))
        return ok({"pageInfo": {"results": len(found)}, "results": found[skip : skip + take]})

    def servers() -> httpx.Response:
        # One default server of each kind, and one for 4K.
        return ok(
            [
                {
                    "id": number,
                    "is4k": is4k,
                    "isDefault": True,
                    "preventSearch": False,
                    "tagRequests": False,
                }
                for number, is4k in ((0, False), (1, True))
            ]
        )

    # What seerr_approve_request reads besides: one request, and its title.
    more: dict[str, Any] = {
        "/api/v1/settings/radarr": servers,
        "/api/v1/settings/sonarr": servers,
    }
    for row, wanted in zip(_requests(world), world.requests, strict=True):
        name, tmdb = world.title(wanted.title).name, row["media"]["tmdbId"]
        more[f"/api/v1/request/{row['id']}"] = lambda row=row: ok(row)
        more[f"/api/v1/{row['type']}/{tmdb}"] = lambda name=name, tmdb=tmdb: ok(
            {"id": tmdb, "title": name, "name": name, "seasons": []}
        )
    return route(
        request,
        {
            "/api/v1/request": listed,
            "/api/v1/request/count": counts,
            "/api/v1/user": users,
            **more,
        },
    )


_SOURCE = {HD: "Radarr", UHD: "Radarr", TV: "Sonarr", MUSIC: "Lidarr"}


# --- Prowlarr -------------------------------------------------------------------------------------


def prowlarr(world: World, request: httpx.Request) -> httpx.Response:
    def indexers() -> httpx.Response:
        return ok(
            [
                {
                    "id": i.id,
                    "name": i.name,
                    "protocol": "torrent",
                    "privacy": "private",
                    "enable": True,
                    "priority": 25,
                    "implementation": "Cardigann",
                }
                for i in world.indexers
            ]
        )

    def status() -> httpx.Response:
        return ok(
            [
                {
                    "indexerId": i.id,
                    "disabledTill": iso(NOW + timedelta(hours=6)),
                    "mostRecentFailure": iso(ago(hours=2)),
                    "initialFailure": iso(ago(hours=20)),
                }
                for i in world.indexers
                if not i.up
            ]
        )

    def history() -> httpx.Response:
        by_name = {i.name: i for i in world.indexers}
        records: list[dict[str, Any]] = []
        for number, grab in enumerate(sorted(world.grabs, key=lambda g: g.when, reverse=True)):
            indexer = by_name[grab.indexer]
            records.append(
                {
                    "id": 100 + number,
                    "indexerId": indexer.id,
                    "date": iso(grab.when),
                    "eventType": "releaseGrabbed",
                    "successful": True,
                    "downloadId": _hash_of(world, grab.release),
                    "data": {"grabTitle": grab.release, "source": _SOURCE[grab.instance]},
                }
            )
        for number, indexer in enumerate(i for i in world.indexers if not i.up):
            records.insert(
                0,
                {
                    "id": 900 + number,
                    "indexerId": indexer.id,
                    "date": iso(ago(hours=2)),
                    "eventType": "indexerQuery",
                    "successful": False,
                    "data": {"queryType": "tvsearch", "queryResults": "0", "source": "Sonarr"},
                },
            )
        kind = {"releaseGrabbed": "releaseGrabbed", "indexerQuery": "indexerQuery"}.get(
            request.url.params.get("eventType", "")
        )
        if kind:
            records = [r for r in records if r["eventType"] == kind]
        return ok({"totalRecords": len(records), "records": page_of(request, records)})

    return route(
        request,
        {
            "/api/v1/system/status": lambda: ok(_status("Prowlarr", "1.30.2.4939")),
            "/api/v1/health": lambda: ok(_health(world, "indexers")),
            "/api/v1/indexer": indexers,
            "/api/v1/indexerstatus": status,
            "/api/v1/history": history,
        },
    )


# --- autobrr --------------------------------------------------------------------------------------


def autobrr(world: World, request: httpx.Request) -> httpx.Response:
    def releases() -> httpx.Response:
        rows: list[dict[str, Any]] = []
        for number, grab in enumerate(sorted(world.grabs, key=lambda g: g.when, reverse=True)):
            download = _download_for(world, grab.release)
            rows.append(
                {
                    "id": 70 + number,
                    "filter_status": "FILTER_APPROVED",
                    "rejections": [],
                    "indexer": {"id": 1, "name": grab.indexer, "identifier": "example"},
                    "filter": "Everything 1080p",
                    "protocol": "torrent",
                    "timestamp": iso(grab.when),
                    "name": grab.release,
                    "size": int((download.size_gb if download else 1.0) * GB),
                    "action_status": [
                        {
                            "id": 1,
                            "status": "PUSH_APPROVED",
                            "action": "Send to client",
                            "type": "QBITTORRENT",
                            "client": grab.client,
                            "filter": "Everything 1080p",
                            "rejections": [],
                            "timestamp": iso(grab.when),
                        }
                    ],
                }
            )
        status = request.url.params.get("push_status")
        if status:
            rows = [r for r in rows if r["action_status"][0]["status"] == status]
        limit = int(request.url.params.get("limit", "20"))
        start = int(request.url.params.get("offset", "0"))
        return ok({"count": len(rows), "next_cursor": 0, "data": rows[start : start + limit]})

    filters = [{"id": 5, "name": "Everything 1080p", "enabled": True, "priority": 10}]
    return route(
        request,
        {
            "/api/config": lambda: ok({"version": "1.60.0"}),
            "/api/irc": lambda: ok(
                [
                    {
                        "id": 1,
                        "name": "Example Net",
                        "enabled": True,
                        "connected": True,
                        "connected_since": iso(ago(days=9)),
                        "healthy": True,
                        "channels": [
                            {
                                "name": "#announce",
                                "enabled": True,
                                "state": "Monitoring",
                                "monitoring": True,
                                "last_announce": iso(ago(minutes=7)),
                            }
                        ],
                    }
                ]
            ),
            "/api/filters": lambda: ok(filters),
            "/api/release": releases,
        },
    )


__all__ = ["HD", "UHD", "autobrr", "prowlarr", "radarr", "seerr", "sonarr"]
