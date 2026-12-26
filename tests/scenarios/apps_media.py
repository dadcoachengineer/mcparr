"""The media servers (Plex, Jellyfin, Emby) and the two that watch them (Tautulli, Tracearr)."""

from __future__ import annotations

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

import httpx

from scenarios.apps_base import missing, ok, route
from scenarios.world import (
    GLASS,
    HARD,
    HD,
    LANTERN,
    UHD,
    UNSEEN,
    Copy,
    Play,
    Stream,
    Title,
    World,
    ago,
    episode_key,
    epoch,
    iso,
)

GB = 10**9
PAPER_EPISODES = range(1, 6)
TRACEARR_KEY = "trr_pub_" + "Abcd1234" * 5 + "xyz"
RESOLUTION = {
    "Bluray-1080p": ("1080", 1080),
    "WEBDL-1080p": ("1080", 1080),
    "Remux-2160p": ("4k", 2160),
}


def _copies(world: World, key: str) -> list[Copy]:
    return [c for c in world.copies if c.title == key and c.imported is not None]


def _added(world: World, key: str) -> Any:
    copies = _copies(world, key)
    return max((c.imported for c in copies if c.imported), default=ago(days=30))


@dataclass(frozen=True)
class Row:
    """A title or an episode as every media server sees it, before each says it in its words."""

    title: Title
    episode: tuple[int, int] | None
    key: str  # the title's key, or the episode's
    added: Any
    copies: tuple[Copy, ...]


def library_rows(world: World, *, only: frozenset[str] | None = None) -> list[Row]:
    """Everything a media server has scanned, newest first (a show's episodes, not the show)."""
    rows = []
    for title in world.titles:
        if only is not None and title.key not in only:
            continue
        if title.kind == "show":
            for number in PAPER_EPISODES:
                key = episode_key(title.key, (2, number))
                copies = tuple(c for c in _copies(world, title.key) if c.episode == (2, number))
                if key in world.scanned and copies:
                    rows.append(Row(title, (2, number), key, copies[0].imported, copies))
        elif title.key in world.scanned:
            rows.append(
                Row(
                    title,
                    None,
                    title.key,
                    _added(world, title.key),
                    tuple(_copies(world, title.key)),
                )
            )
    return sorted(rows, key=lambda r: r.added, reverse=True)


def person_name(world: World, key: str, server: str) -> str:
    person = world.person(key)
    return person.plex if server == "plex" else person.jellyfin


# --- Plex -----------------------------------------------------------------------------------------

PLEX_KEYS = {"lantern": 501, "glass": 502, "hard": 503, "unseen": 504, "quiet": 700, "paper": 600}


def plex_key(world: World, row: Row) -> int:
    if row.episode is not None:
        return 6000 + row.episode[1]
    return PLEX_KEYS.get(row.title.key, 1000 + world.titles.index(row.title))


def _plex_meta(world: World, row: Row) -> dict[str, Any]:
    kind = "episode" if row.episode else {"movie": "movie", "album": "album"}[row.title.kind]
    meta: dict[str, Any] = {
        "ratingKey": str(plex_key(world, row)),
        "type": kind,
        "title": row.title.name if not row.episode else f"Chapter {row.episode[1]}",
        "year": row.title.year,
        "addedAt": epoch(row.added),
        "librarySectionID": 2 if row.episode else 3 if kind == "album" else 1,
        "guid": f"plex://{kind}/fake{plex_key(world, row)}",
        "Media": [
            {
                "videoResolution": RESOLUTION.get(c.quality, ("1080", 1080))[0],
                "height": RESOLUTION.get(c.quality, ("1080", 1080))[1],
                "width": 3840 if c.quality.startswith("Remux") else 1920,
                "container": "mkv",
                "videoCodec": "hevc" if c.quality.startswith("Remux") else "h264",
                "duration": 7_200_000,
                "bitrate": 8000,
                "Part": [{"size": int(c.size_gb * GB)}],
            }
            for c in row.copies
        ],
        "Guid": [
            {"id": f"{scheme}://{value}"}
            for scheme, value in (
                ("imdb", row.title.imdb),
                ("tmdb", row.title.tmdb),
                ("tvdb", row.title.tvdb),
            )
            if value is not None and not row.episode
        ],
    }
    if row.episode:
        meta.update(
            grandparentTitle=row.title.name,
            parentTitle=f"Season {row.episode[0]}",
            parentIndex=row.episode[0],
            index=row.episode[1],
        )
        meta["Guid"] = []
    if kind == "album":
        meta["parentTitle"] = "The Example Band"
    return meta


def _scanned_at(world: World, section: int) -> int:
    """When Plex last scanned a library: when its newest item that it knows was added."""
    wanted = {1: "movie", 2: "episode", 3: "album"}[section]
    kinds = [_plex_meta(world, r) for r in library_rows(world)]
    times = [m["addedAt"] for m in kinds if m["type"] == wanted]
    return max(times, default=epoch(ago(days=30)))


def _container(**fields: Any) -> dict[str, Any]:
    return {"MediaContainer": {"size": 0, **fields}}


def plex(world: World, request: httpx.Request) -> httpx.Response:
    rows = library_rows(world)
    path = request.url.path
    params = request.url.params
    if path.startswith("/library/metadata/"):
        wanted = path.rsplit("/", 1)[1]
        found = [r for r in rows if str(plex_key(world, r)) == wanted]
        return ok(_container(Metadata=[_plex_meta(world, found[0])])) if found else missing()
    size = int(params.get("X-Plex-Container-Size", "50"))
    start = int(params.get("X-Plex-Container-Start", "0"))

    def recent() -> httpx.Response:
        metas = [_plex_meta(world, r) for r in rows]
        if path.startswith("/library/sections/"):  # one library: 1 is the films, 2 the shows
            kind = {"1": "movie", "2": "episode"}.get(path.split("/")[3])
            metas = [m for m in metas if m["type"] == kind]
        return ok(
            _container(totalSize=len(metas), offset=start, Metadata=metas[start : start + size])
        )

    def sessions() -> httpx.Response:
        live = [s for s in world.streams if s.server == "plex"]
        return ok(_container(size=len(live), Metadata=[_plex_session(world, s) for s in live]))

    section = (
        path.split("/")[3]
        if path.startswith("/library/sections/") and path.endswith("/all")
        else ""
    )

    def titled() -> httpx.Response:
        term = (params.get("title") or "").lower()
        kind = {"1": "movie", "2": "episode", "3": "album"}.get(section)
        found = [
            _plex_meta(world, r)
            for r in rows
            if term in r.title.name.lower() and _plex_meta(world, r)["type"] == kind
        ]
        if kind == "episode":
            shows = {r.title.key: r.title for r in rows if r.episode}
            found = [
                {"ratingKey": "600", "type": "show", "title": t.name, "year": t.year}
                for t in shows.values()
                if term in t.name.lower()
            ]
        return ok(_container(totalSize=len(found), Metadata=found[start : start + size]))

    if path.startswith("/library/sections/") and path.endswith("/collections"):
        return ok(_container(size=0, Metadata=[]))  # the world has no collection
    if path.startswith("/library/sections/") and path.endswith("/recentlyAdded"):
        return recent()
    if section:
        return titled()
    return route(
        request,
        {
            "/identity": lambda: ok(
                _container(
                    claimed=True,
                    machineIdentifier="fake-machine-id-1111",
                    version="1.42.1.10060-4e8b05daf",
                )
            ),
            "/library/sections": lambda: ok(
                _container(
                    size=3,
                    Directory=[
                        {
                            "key": str(number),
                            "title": name,
                            "type": kind,
                            "refreshing": False,
                            "scannedAt": _scanned_at(world, number),
                        }
                        for number, name, kind in (
                            (1, "Movies", "movie"),
                            (2, "TV", "show"),
                            (3, "Music", "artist"),
                        )
                    ],
                )
            ),
            "/library/recentlyAdded": recent,
            "/status/sessions": sessions,
        },
    )


def _plex_session(world: World, stream: Stream) -> dict[str, Any]:
    row = next(r for r in library_rows(world) if r.title.key == stream.title)
    meta = _plex_meta(world, row)
    meta.update(
        sessionKey="27",
        viewOffset=600_000,
        duration=7_200_000,
        User={
            "id": "1"
            if world.people[0].key == stream.person
            else str(world.person(stream.person).plex_id),
            "title": person_name(world, stream.person, "plex"),
        },
        Player={
            "title": "Living Room TV",
            "product": "Plex for Roku",
            "platform": "Roku",
            "state": "playing",
            "local": True,
        },
        Session={"id": "fake-session-id-0000", "bandwidth": 4500, "location": "lan"},
    )
    if stream.transcode:
        meta["TranscodeSession"] = {
            "key": "/transcode/sessions/fake0000",
            "videoDecision": "transcode",
        }
    return meta


# --- Jellyfin and Emby ----------------------------------------------------------------------------


@dataclass(frozen=True)
class Dialect:
    name: str
    prefix: str
    version: str
    only: frozenset[str]  # the titles this server has scanned
    ident: Callable[[int], str]
    # Emby 4.10 leaves ProductionYear, IndexNumber and SeriesName out of an item unless the
    # ``Fields`` of the request name them (#496).
    only_if_asked: bool = False


def _hex(number: int) -> str:
    return f"{number:032x}"


JELLYFIN = Dialect(
    "jellyfin",
    "",
    "10.11.3",
    frozenset({"lantern", "glass", "hard", "paper"}),
    lambda n: _hex(0xA000 + n),
)
EMBY = Dialect(
    "emby",
    "/emby",
    "4.9.1.80",
    frozenset({"lantern", "glass"}),
    lambda n: str(7000 + n),
    only_if_asked=True,
)
LEFT_OUT = ("ProductionYear", "IndexNumber", "SeriesName")


SERVERS = {"jellyfin": JELLYFIN, "emby": EMBY}


def library_key(
    world: World, server: str, title: str, episode: tuple[int, int] | None = None
) -> str:
    """The id the media server itself gives an item: a Plex rating key, a Jellyfin or Emby id."""
    index = [t.key for t in world.titles].index(title) + 1
    if server == "plex":
        if episode is not None:
            return str(6000 + episode[1])
        return str(PLEX_KEYS.get(title, 1000 + index))
    return SERVERS[server].ident(50 + episode[1] if episode else index)


def show_key(world: World, server: str, title: str) -> str:
    """The id the media server gives the show an episode belongs to."""
    if server == "plex":
        return str(PLEX_KEYS[title])
    return SERVERS[server].ident([t.key for t in world.titles].index(title) + 1)


def _param(request: httpx.Request, name: str) -> str | None:
    for key, value in request.url.params.items():
        if key.lower() == name.lower():
            return value
    return None


def user_guid(d: Dialect, number: int) -> str:
    """The id a server gives its user: 32 hex digits, so a path can hold it."""
    return d.ident(300 + number) if d.name == "jellyfin" else _hex(0xB000 + number)


def _user_of(world: World, d: Dialect, request: httpx.Request, path: str) -> str | None:
    """The person a read of items is for, by the user id in the path (Emby) or the query."""
    found = re.fullmatch(r"/Users/([0-9a-f]{32})/Items", path)
    asked = found.group(1) if found else _param(request, "userId")
    return next(
        (p.key for n, p in enumerate(world.people) if user_guid(d, n) == asked),
        None,
    )


def _with_mark(world: World, d: Dialect, person: str, item: dict[str, Any]) -> dict[str, Any]:
    """The item with this user's mark. A user the world does not let see the item gets none, as
    the real servers do. A play of 90 percent or more on the server counts as a mark."""
    if (d.name, person) in world.blind_users:
        return {}
    title = next(
        t
        for t in world.titles
        if item["Name"] == t.name
        or (item.get("SeriesName") == t.name and item["Type"] == "Episode")
    )
    episode = (
        (item["ParentIndexNumber"], item["IndexNumber"]) if item["Type"] == "Episode" else None
    )
    copy = 1 if item["Id"] == d.ident(80 + world.titles.index(title) + 1) else 0
    marked = any(
        m.server == d.name
        and (m.title, m.person, m.episode, m.copy) == (title.key, person, episode, copy)
        for m in world.marks
    ) or (
        copy == 0
        and any(
            p.server == d.name
            and (p.title, p.person, p.episode) == (title.key, person, episode)
            and p.percent >= 90
            for p in world.plays
        )
    )
    return {**item, "UserData": {"Played": marked, "PlayCount": 0, "PlaybackPositionTicks": 0}}


def _mb_item(
    world: World,
    d: Dialect,
    row: Row,
    *,
    detail: bool,
    asked: str = "ProductionYear",
    copy: int = 0,
) -> dict[str, Any]:
    index = world.titles.index(row.title) + 1
    ident = d.ident(index if not row.episode else 50 + row.episode[1])
    if copy:
        ident = d.ident(80 + index)
    item: dict[str, Any] = {
        "Name": row.title.name if not row.episode else f"Chapter {row.episode[1]}",
        "Id": ident,
        "Type": "Episode"
        if row.episode
        else "MusicAlbum"
        if row.title.kind == "album"
        else "Movie",
        "ProductionYear": row.title.year,
        "DateCreated": iso(row.added),
        "ParentId": d.ident(900),
    }
    if row.episode:
        item.update(
            SeriesName=row.title.name,
            SeasonName=f"Season {row.episode[0]}",
            ParentIndexNumber=row.episode[0],
            IndexNumber=row.episode[1],
        )
    if d.only_if_asked:
        for name in LEFT_OUT:
            if name not in asked:
                item.pop(name, None)
    if detail:
        item["ProviderIds"] = {
            k: str(v)
            for k, v in (
                ("Imdb", row.title.imdb),
                ("Tmdb", row.title.tmdb),
                ("Tvdb", row.title.tvdb),
            )
            if v is not None and not row.episode
        }
        item["MediaSources"] = [
            {
                "Id": d.ident(700 + n),
                "Container": "mkv",
                "Size": int(c.size_gb * GB),
                "RunTimeTicks": 72_000_000_000,
                "Bitrate": 8_000_000,
                "MediaStreams": [
                    {
                        "Type": "Video",
                        "Codec": "hevc" if c.quality.startswith("Remux") else "h264",
                        "Width": 3840 if c.quality.startswith("Remux") else 1920,
                        "Height": RESOLUTION.get(c.quality, ("1080", 1080))[1],
                    }
                ],
            }
            for n, c in enumerate(row.copies)
        ]
    return item


def mediabrowser(d: Dialect) -> Callable[[World, httpx.Request], httpx.Response]:
    def handle(world: World, request: httpx.Request) -> httpx.Response:
        held = d.only | {t for server, t in world.also_on if server == d.name}
        rows = library_rows(world, only=held)
        path = request.url.path.removeprefix(d.prefix)

        def items() -> httpx.Response:
            found = list(rows)
            ids = _param(request, "ids")
            types = _param(request, "includeItemTypes")
            term = _param(request, "searchTerm")
            parent = _param(request, "parentId")
            asked = _param(request, "fields") or ""
            detail = "ProviderIds" in asked
            built = [_mb_item(world, d, r, detail=detail, asked=asked) for r in found]
            built += [
                _mb_item(world, d, r, detail=detail, asked=asked, copy=1)
                for r in found
                if (d.name, r.title.key) in world.second_copies
            ]
            user = _user_of(world, d, request, path)
            if user is not None and _param(request, "enableUserData") == "true":
                built = [_with_mark(world, d, user, i) for i in built]
                built = [i for i in built if i]
            if _param(request, "isPlayed") == "true" and user is not None:
                # A user's own list of what they played: an item they may not see is not in it.
                marked = [_with_mark(world, d, user, i) for i in built]
                built = [m for m in marked if m and m["UserData"]["Played"]]
            if ids is not None:
                built = [i for i in built if i["Id"] in ids.split(",")]
            if types is not None:
                built = [i for i in built if i["Type"] in types.split(",")]
            if term is not None:
                built = [i for i in built if term.lower() in i["Name"].lower()]
            if parent is not None and parent != d.ident(900):
                built = []
            by = _param(request, "sortBy") or ""
            if by.startswith("DateCreated"):
                built.sort(key=lambda i: (i["DateCreated"], i["Name"]), reverse=True)
            elif by.startswith("SortName"):
                built.sort(key=lambda i: i["Name"])
            limit = int(_param(request, "limit") or len(built) or 1)
            start = int(_param(request, "startIndex") or 0)
            return ok(
                {
                    "Items": built[start : start + limit],
                    "TotalRecordCount": len(built),
                    "StartIndex": start,
                }
            )

        def sessions() -> httpx.Response:
            live = [s for s in world.streams if s.server == d.name]
            out = []
            for number, stream in enumerate(live):
                row = next(r for r in library_rows(world) if r.title.key == stream.title)
                out.append(
                    {
                        "Id": d.ident(800 + number),
                        "UserId": d.ident(300 + world.people.index(world.person(stream.person))),
                        "UserName": person_name(world, stream.person, d.name),
                        "Client": "Roku",
                        "DeviceName": "Living Room TV",
                        "NowPlayingItem": _mb_item(world, d, row, detail=False),
                        "PlayState": {
                            "PositionTicks": 6_000_000_000,
                            "IsPaused": False,
                            "PlayMethod": "Transcode" if stream.transcode else "DirectPlay",
                        },
                        **(
                            {
                                "TranscodingInfo": {
                                    "VideoCodec": "h264",
                                    "IsVideoDirect": False,
                                    "TranscodeReasons": [stream.reason] if stream.reason else [],
                                }
                            }
                            if stream.transcode
                            else {}
                        ),
                    }
                )
            return ok(out)

        def activity() -> httpx.Response:
            entries = []
            for number, play in enumerate(
                sorted(
                    (p for p in world.plays if p.server == d.name),
                    key=lambda p: p.when,
                    reverse=True,
                )
            ):
                title = world.title(play.title)
                person = world.person(play.person)
                entries.append(
                    {
                        "Id": 1000 + number,
                        "Name": f"{person_name(world, play.person, d.name)} has finished playing "
                        f"{title.name}",
                        "Type": "VideoPlaybackStopped",
                        "Date": iso(play.when),
                        # Emby's log names a user by a whole number, Jellyfin's by the user's GUID.
                        "UserId": str(300 + world.people.index(person))
                        if d.name == "emby"
                        else user_guid(d, world.people.index(person)),
                        "ItemId": d.ident(world.titles.index(title) + 1),
                    }
                )
            start = int(_param(request, "startIndex") or 0)
            size = int(_param(request, "limit") or len(entries) or 1)
            return ok(
                {
                    "Items": entries[start : start + size],
                    "TotalRecordCount": len(entries),
                    "StartIndex": start,
                }
            )

        pretty = f"{d.name.capitalize()} Server"
        public = {"ServerName": pretty, "Version": d.version, "Id": "fakeserverid0000"}
        folder = {
            "Name": "Movies",
            "CollectionType": "movies",
            "ItemId": d.ident(900),
            "RefreshStatus": "Idle",
        }
        listed: dict[str, Callable[[], httpx.Response]] = {
            "/System/Info/Public": lambda: ok(public),
            "/System/Info": lambda: ok({**public, "HasPendingRestart": False}),
            "/Items": items,
            "/Sessions": sessions,
            "/System/ActivityLog/Entries": activity,
            "/ScheduledTasks": lambda: ok(
                [
                    {
                        "Name": "Scan Media Library",
                        "Key": "RefreshLibrary",
                        "Id": d.ident(600),
                        "State": "Idle",
                        "IsHidden": False,
                        "LastExecutionResult": {
                            "EndTimeUtc": iso(ago(hours=6)),
                            "Status": "Completed",
                        },
                    }
                ]
            ),
            "/Users": lambda: ok(
                [
                    {"Name": person_name(world, p.key, d.name), "Id": user_guid(d, n)}
                    for n, p in enumerate(world.people)
                ]
            ),
            "/Users/Query": lambda: ok(
                {
                    "Items": [
                        {"Name": person_name(world, p.key, d.name), "Id": user_guid(d, n)}
                        for n, p in enumerate(world.people)
                    ],
                    "TotalRecordCount": len(world.people) + world.unlisted_users,
                }
            ),
            "/Library/VirtualFolders": lambda: ok([folder]),
            "/Library/VirtualFolders/Query": lambda: ok({"Items": [folder], "TotalRecordCount": 1}),
        }
        if d.name == "emby" and re.fullmatch(r"/Users/[0-9a-f]{32}/Items", path):
            return items()
        if d.name == "emby" and re.fullmatch(r"/Users/\d+", path):
            number = int(path.rsplit("/", 1)[1])
            return (
                ok(
                    {
                        "Name": person_name(world, world.people[number - 300].key, "emby"),
                        "Id": user_guid(d, number - 300),
                    }
                )
                if 300 <= number < 304
                else missing()
            )
        return route(httpx.Request("GET", request.url.copy_with(path=path)), listed)

    return handle


# --- Tautulli -------------------------------------------------------------------------------------


def _play_row(world: World, number: int, play: Play) -> dict[str, Any]:
    title = world.title(play.title)
    person = world.person(play.person)
    row = next(
        (r for r in library_rows(world) if r.title.key == play.title and r.episode == play.episode),
        None,
    )
    key = plex_key(world, row) if row else 0
    state = 1 if play.percent >= 90 else 0.5 if play.percent >= 10 else 0
    return {
        "reference_id": number,
        "row_id": number,
        "id": number,
        "date": epoch(play.when),
        "started": epoch(play.when),
        "stopped": epoch(play.when) + 3000,
        "duration": 3000,
        "friendly_name": person.tautulli,
        "user": person.tautulli.lower().replace(" ", "-"),
        "user_id": person.plex_id,
        "platform": "Roku",
        "product": "Plex for Roku",
        "player": "Living Room TV",
        "media_type": "episode" if play.episode else "movie",
        "rating_key": key,
        "full_title": title.name
        if not play.episode
        else f"{title.name} - Chapter {play.episode[1]}",
        "title": title.name,
        "grandparent_title": title.name if play.episode else "",
        "year": title.year,
        "grandparent_rating_key": PLEX_KEYS["paper"] if play.episode else "",
        "parent_rating_key": 650 + play.episode[0] if play.episode else "",
        "media_index": play.episode[1] if play.episode else None,
        "parent_media_index": play.episode[0] if play.episode else None,
        "transcode_decision": "transcode" if play.version == "uhd" else "direct play",
        "percent_complete": play.percent,
        "watched_status": state,
    }


# The columns Tautulli's ``search`` looks in (``get_history``'s columns that are searchable).
_SEARCHED = ("friendly_name", "ip_address", "platform", "product", "player", "full_title")


def _history_rows(world: World, params: Mapping[str, str]) -> list[dict[str, Any]]:
    """The made-up plays that Tautulli's ``get_history`` narrows to, by each filter it takes."""
    plays = sorted(
        (p for p in world.plays if p.server == "plex"), key=lambda p: p.when, reverse=True
    )
    rows = [_play_row(world, n + 1, p) for n, p in enumerate(plays)]
    if kind := params.get("media_type"):
        rows = [r for r in rows if r["media_type"] == kind]
    for name in ("rating_key", "parent_rating_key", "grandparent_rating_key"):
        if wanted := params.get(name):
            rows = [r for r in rows if str(r[name]) in wanted.split(",")]
    if wanted := params.get("user_id"):
        rows = [r for r in rows if str(r["user_id"]) in wanted.split(",")]
    if text := params.get("search"):
        rows = [
            r
            for r in rows
            if any(text.casefold() in str(r.get(c, "")).casefold() for c in _SEARCHED)
        ]
    return rows


def tautulli(world: World, request: httpx.Request) -> httpx.Response:
    cmd = request.url.params.get("cmd", "")

    def envelope(data: object) -> httpx.Response:
        return ok({"response": {"result": "success", "message": None, "data": data}})

    if cmd == "get_tautulli_info":
        return envelope({"tautulli_version": "v2.15.1", "tautulli_branch": "master"})
    if cmd == "get_activity":
        live = [s for s in world.streams if s.server == "plex"]
        return envelope(
            {
                "stream_count": str(len(live)),
                "stream_count_transcode": sum(s.transcode for s in live),
                "stream_count_direct_play": sum(not s.transcode for s in live),
                "stream_count_direct_stream": 0,
                "total_bandwidth": 4500 * len(live),
                "sessions": [
                    {
                        "session_key": "27",
                        "media_type": "movie",
                        "title": world.title(s.title).name,
                        "friendly_name": world.person(s.person).tautulli,
                        "state": "playing",
                        "progress_percent": "8",
                        "transcode_decision": "transcode" if s.transcode else "direct play",
                        "player": "Living Room TV",
                        "product": "Plex for Roku",
                        "location": "lan",
                        "bandwidth": "4500",
                    }
                    for s in live
                ],
            }
        )
    if cmd == "get_users":
        # Tautulli's users table: every person the world has, with what it holds beyond the id.
        return envelope(
            [
                {
                    "row_id": n + 1,
                    "user_id": str(p.plex_id),
                    "username": p.tautulli.lower().replace(" ", "-"),
                    "friendly_name": p.tautulli,
                    "email": p.email,
                    "is_active": 1,
                    "is_archived": 0,
                }
                for n, p in enumerate(world.people)
            ]
        )
    if cmd == "get_history":
        rows = _history_rows(world, request.url.params)
        start = int(request.url.params.get("start", "0"))
        length = int(request.url.params.get("length", "25"))
        return envelope(
            {
                "draw": 1,
                "recordsTotal": len(rows),
                "recordsFiltered": len(rows),
                "data": rows[start : start + length],
            }
        )
    if cmd == "get_libraries_table":
        return envelope(
            {
                "recordsTotal": 2,
                "data": [
                    {
                        "section_id": 1,
                        "section_name": "Movies",
                        "section_type": "movie",
                        "count": "5",
                        "plays": len(_history_rows(world, {})),
                        "is_active": 1,
                    },
                    {
                        "section_id": 2,
                        "section_name": "TV",
                        "section_type": "show",
                        "count": "1",
                        "plays": 1,
                        "is_active": 1,
                    },
                ],
            }
        )
    return httpx.Response(
        400, json={"response": {"result": "error", "message": "unknown", "data": None}}
    )


# --- Tracearr -------------------------------------------------------------------------------------


def _uuid(group: int, number: int) -> str:
    return f"00000000-0000-4000-8000-{group:04d}{number:08d}"


# The group of the ids Tracearr gives a person's account on each kind of media server.
ACCOUNT_GROUP = {"plex": 2, "jellyfin": 8, "emby": 9}


def _tracearr_users(world: World) -> list[dict[str, Any]]:
    """Tracearr's users: each has an account on every media server, with the id the server itself
    gives the person (plex.tv's number for Plex, the user's GUID for Jellyfin and Emby)."""
    out = []
    for number, person in enumerate(world.people):
        accounts = [
            {
                "server_type": "plex",
                "server_user_id": _uuid(ACCOUNT_GROUP["plex"], number),
                "external_user_id": str(person.plex_id),
            },
            {
                "server_type": "jellyfin",
                "server_user_id": _uuid(ACCOUNT_GROUP["jellyfin"], number),
                "external_user_id": user_guid(JELLYFIN, number),
            },
            {
                "server_type": "emby",
                "server_user_id": _uuid(ACCOUNT_GROUP["emby"], number),
                "external_user_id": user_guid(EMBY, number),
            },
        ]
        out.append({"id": _uuid(1, number), "username": person.tracearr, "accounts": accounts})
    return out


def tracearr(world: World, request: httpx.Request) -> httpx.Response:
    api = "/api/v2/public"
    params = request.url.params

    def user(person_key: str, server: str = "plex") -> dict[str, Any]:
        person = world.person(person_key)
        number = world.people.index(person)
        return {
            "id": _uuid(1, number),
            "server_user_id": _uuid(ACCOUNT_GROUP[server], number),
            "username": person.tracearr,
            "thumb_url": None,
            "avatar_url": None,
        }

    def ids(title: Title) -> dict[str, Any]:
        if title.key == HARD:  # Tracearr could not match this film: no ids, only the server's key
            return {"imdb_id": None, "tmdb_id": None, "tvdb_id": None}
        return {"imdb_id": title.imdb, "tmdb_id": title.tmdb, "tvdb_id": title.tvdb}

    def keys(server: str, title: str, episode: tuple[int, int] | None) -> dict[str, Any]:
        return {
            "rating_key": library_key(world, server, title, episode),
            "grandparent_rating_key": show_key(world, server, title) if episode else None,
        }

    def history() -> httpx.Response:
        plays = sorted(world.plays, key=lambda p: p.when, reverse=True)
        rows = []
        for number, play in enumerate(plays):
            title = world.title(play.title)
            rows.append(
                {
                    "id": _uuid(3, number),
                    "server_id": _uuid(4, 1 if play.server == "plex" else 2),
                    "server_name": play.server.capitalize(),
                    "server_type": play.server,
                    "state": "stopped",
                    "media_type": "episode" if play.episode else "movie",
                    "media_title": title.name if not play.episode else f"Chapter {play.episode[1]}",
                    "show_title": title.name if play.episode else None,
                    "season_number": play.episode[0] if play.episode else None,
                    "episode_number": play.episode[1] if play.episode else None,
                    "year": title.year,
                    "duration_ms": 7_200_000,
                    "progress_ms": 72_000 * play.percent,
                    "percent_complete": float(play.percent),
                    "started_at": iso(play.when).replace("Z", ".000Z"),
                    "stopped_at": iso(play.when + timedelta(hours=2)).replace("Z", ".000Z"),
                    "watched": play.percent >= 90,
                    "is_transcode": play.version == "uhd",
                    "video_decision": "transcode" if play.version == "uhd" else "directplay",
                    "audio_decision": "directplay",
                    **ids(title),
                    **keys(play.server, play.title, play.episode),
                    "user": user(play.person, play.server),
                    "player": "Living Room TV",
                }
            )
        for key in ("tmdb_id", "imdb_id", "tvdb_id"):
            wanted = params.get(key)
            if wanted is not None:
                rows = [r for r in rows if str(r[key]) == wanted]
        if params.get("watched") in ("true", "false"):
            rows = [r for r in rows if r["watched"] == (params["watched"] == "true")]
        who = params.get("user_id")
        if who:
            rows = [r for r in rows if r["user"]["id"] == who]
        for argument, key in (
            ("media_type", "media_type"),
            ("rating_key", "rating_key"),
            ("server_id", "server_id"),
        ):
            if params.get(argument) is not None:
                rows = [r for r in rows if str(r[key]) == params[argument]]
        size = int(params.get("pageSize", "25"))
        start = int((params.get("cursor") or "c0")[1:])
        nxt = f"c{start + size}" if start + size < len(rows) else None
        return ok(
            {"data": rows[start : start + size], "meta": {"nextCursor": nxt, "pageSize": size}}
        )

    def streams() -> httpx.Request | httpx.Response:
        live = [s for s in world.streams if s.server in ("plex", "jellyfin", "emby")]
        data = []
        for number, stream in enumerate(live):
            title = world.title(stream.title)
            data.append(
                {
                    "id": _uuid(5, number),
                    "server_id": _uuid(4, 1),
                    "server_name": stream.server.capitalize(),
                    "server_type": stream.server,
                    "username": world.person(stream.person).tracearr,
                    "media_title": title.name,
                    "media_type": "movie",
                    "state": "playing",
                    "progress_ms": 600_000,
                    "duration_ms": 7_200_000,
                    "is_transcode": stream.transcode,
                    "video_decision": "transcode" if stream.transcode else "directplay",
                    "audio_decision": "directplay",
                    "transcode_info": {"reasons": [stream.reason]}
                    if stream.transcode and stream.reason
                    else None,
                    **ids(title),
                    **keys(stream.server, stream.title, None),
                    "player": "Living Room TV",
                }
            )
        total = len(data)
        return ok(
            {
                "data": data,
                "summary": {
                    "total": total,
                    "transcodes": sum(s.transcode for s in live),
                    "audio_transcodes": 0,
                    "direct_streams": 0,
                    "direct_plays": sum(not s.transcode for s in live),
                    "total_bitrate": "9 Mbps",
                    "by_server": [],
                },
            }
        )

    def watched() -> httpx.Response:
        rows = []
        seen: dict[str, list[Play]] = {}
        for play in world.plays:
            seen.setdefault(play.title, []).append(play)
        for key, plays in seen.items():
            title = world.title(key)
            best = max(p.percent for p in plays)
            rows.append(
                {
                    "media_id": _uuid(6, world.titles.index(title)),
                    "media_type": "show" if title.kind == "show" else "movie",
                    "title": title.name,
                    "year": title.year,
                    **ids(title),
                    "watched_state": "watched" if best >= 90 else "partial",
                    "plays": len(plays),
                    "last_watched_day": iso(max(p.when for p in plays))[:10],
                    "episodes_watched": None,
                    "episode_count": None,
                }
            )
        kind = params.get("media_type", "movie")
        rows = [r for r in rows if r["media_type"] == kind]
        size = int(params.get("pageSize", "25"))
        start = int((params.get("cursor") or "c0")[1:])
        nxt = f"c{start + size}" if start + size < len(rows) else None
        return ok(
            {"data": rows[start : start + size], "meta": {"nextCursor": nxt, "pageSize": size}}
        )

    return route(
        request,
        {
            f"{api}/servers": lambda: ok(
                {
                    "data": [
                        {
                            "server_id": _uuid(4, 1),
                            "server_name": "Plex",
                            "status": "up",
                            "reason": None,
                            "server_type": "plex",
                            "historical": False,
                            "active_streams": len([s for s in world.streams if s.server == "plex"]),
                            "version": "1.42.1.10060",
                        }
                    ],
                    "tracearr_version": "3.4.0",
                }
            ),
            f"{api}/streams": streams,  # type: ignore[dict-item]
            f"{api}/history": history,
            f"{api}/users": lambda: ok(
                {"data": _tracearr_users(world), "meta": {"nextCursor": None, "pageSize": 100}}
            ),
            f"{api}/watched-media": watched,
            f"{api}/top-media": lambda: ok(
                {"data": [], "meta": {"nextCursor": None, "pageSize": 100}}
            ),
            f"{api}/violations": lambda: ok(
                {"data": [], "meta": {"nextCursor": None, "pageSize": 25}}
            ),
        },
    )


__all__ = [
    "EMBY",
    "GLASS",
    "HD",
    "JELLYFIN",
    "LANTERN",
    "TRACEARR_KEY",
    "UHD",
    "UNSEEN",
    "mediabrowser",
    "plex",
    "tautulli",
    "tracearr",
]
