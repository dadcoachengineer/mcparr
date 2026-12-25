"""The links between the apps: for each step a title takes, how two answers can be joined.

Each entry names two answers (a tool, its arguments and the rows it returns) and says how their
rows about the same thing join: by an ``id`` (a value both rows hold that no other thing's row
holds), by a ``name`` (only a title, a release or a user name does) or not at all (``none``).
``test_links.py`` measures every entry on the made-up world (see ``proof.py`` for how), in both
directions, and fails when the table and the tools disagree: a link that gets worse is caught, and
a better one has to be written down here.

To add a link, write an ``End`` for each side if the tool has none yet, add a ``Link``, run
``uv run pytest tests/scenarios/test_links.py`` and put what it measures in ``join``. Then write
the table into docs/testing-questions.md with ``PYTHONPATH=tests uv run python -m
scenarios.links`` (a test checks that the two agree).
"""

from __future__ import annotations

import html
from collections.abc import Callable
from dataclasses import dataclass, replace
from typing import Any

from scenarios.proof import FENCE, Row
from scenarios.world import (
    GLASS,
    HARD,
    HD,
    LANTERN,
    MUSIC,
    TV,
    UHD,
    UNSEEN,
    QueueItem,
    Stream,
    World,
    album_stuck,
    episode_not_imported,
    leaving_soon,
    nzbget_for_both,
    subtitles_missing,
    usenet_stuck,
)

type Call = tuple[str, dict[str, Any]]


@dataclass(frozen=True)
class End:
    """One side of a link: the calls that give its rows, and whom each row is about."""

    label: str  # tool and field, as the table shows it
    calls: Callable[[World], list[Call]]
    rows: Callable[[World, dict[str, Any], dict[str, Any]], list[Row]]


@dataclass(frozen=True)
class Link:
    key: str
    step: str  # the step a title takes
    a: End
    b: End
    join: dict[str, str] | str  # per thing, or one answer for all
    via: str  # what joins them, or what is missing
    smallest: str  # the smallest addition that would make a better join (name and none only)
    setup: Callable[[World], World] = lambda w: w
    suspected: bool = False

    def expected(self, subject: str) -> str:
        return self.join if isinstance(self.join, str) else self.join[subject]


# --- who a row is about, by what the world says -------------------------------------------------


def plain(text: Any) -> str:
    return " ".join(html.unescape(FENCE.sub("", str(text))).casefold().split())


def title_of(world: World, row: Any) -> str | None:
    """The title a row is about, found from its release or its title (the world's own names)."""
    found: list[str] = []

    def walk(node: Any) -> None:
        if isinstance(node, dict):
            for child in node.values():
                walk(child)
        elif isinstance(node, list):
            for child in node:
                walk(child)
        elif isinstance(node, str):
            text = plain(node)
            for title in world.titles:
                if text == plain(title.release) or plain(title.name) in text:
                    found.append(title.key)

    walk(row)
    return found[0] if found else None


def titled(items: str) -> Callable[[World, dict[str, Any], dict[str, Any]], list[Row]]:
    def rows(world: World, _: dict[str, Any], data: dict[str, Any]) -> list[Row]:
        out: list[Row] = []
        for row in data[items]:
            subject = title_of(world, row)
            if subject is not None:
                # A person's code is about the person, not the title they watched.
                out.append((subject, {k: v for k, v in row.items() if k != "person"}))
        return out

    return rows


def one_call(tool: str, **arguments: Any) -> Callable[[World], list[Call]]:
    return lambda _: [(tool, dict(arguments))]


def arr_items(tool: str, instance: str) -> Callable[[World], list[Call]]:
    return lambda w: [
        (tool, {"instance": instance, "id": c.arr_id})
        for c in w.copies
        if c.instance == instance
        and c.title in {t.key for t in w.titles}
        and (c.episode is None or c.episode == (2, 5))
    ]


def by_copy(world: World, args: dict[str, Any], data: dict[str, Any]) -> list[Row]:
    copy = next(
        c for c in world.copies if c.arr_id == args["id"] and c.instance == args["instance"]
    )
    return [(copy.title, row) for row in data["items"]]


def request_title(world: World, _: dict[str, Any], data: dict[str, Any]) -> list[Row]:
    by_id = {r.id: r for r in world.requests}
    return [(by_id[row["request_id"]].title, row) for row in data["requests"]]


def request_person(world: World, _: dict[str, Any], data: dict[str, Any]) -> list[Row]:
    """Only what the request says of the person: their name (nothing else is about them)."""
    by_id = {r.id: r for r in world.requests}
    return [
        (by_id[row["request_id"]].person, {"requester": row["requester"], "person": row["person"]})
        for row in data["requests"]
    ]


def person_rows(field_name: str, names: Callable[[Any], str]) -> Callable[..., list[Row]]:
    def rows(world: World, _: dict[str, Any], data: dict[str, Any]) -> list[Row]:
        by_name = {plain(names(p)): p.key for p in world.people}
        out: list[Row] = []
        for row in data[field_name]:
            who = by_name.get(plain(row.get("user", "")))
            if who is not None:
                # Only the fields that are about the person, not the title they watched.
                out.append(
                    (who, {k: v for k, v in row.items() if k in ("user", "user_id", "person")})
                )
        return out

    return rows


# --- the ends ----------------------------------------------------------------------------------

SEERR_TITLES = End(
    "seerr_requests: tmdb_id, tvdb_id, rating_key, jellyfin_media_id, title",
    one_call("seerr_requests", limit=50),
    request_title,
)


def _lookup_calls(world: World) -> list[Call]:
    asked = {r.title for r in world.requests}
    return [
        ("seerr_requests", {"tmdb_id": t.tmdb, "limit": 50})
        for t in world.titles
        if t.tmdb is not None and t.key in asked
    ]


SEERR_LOOKUP = End("seerr_requests (tmdb_id asked): tmdb_id, title", _lookup_calls, request_title)
SEERR_PEOPLE = End(
    "seerr_requests: requester", one_call("seerr_requests", limit=50), request_person
)
RADARR_HD = End("radarr_item (hd): tmdb_id, imdb_id, title", arr_items("radarr_item", HD), by_copy)
RADARR_UHD = End(
    "radarr_item (uhd): tmdb_id, imdb_id, title", arr_items("radarr_item", UHD), by_copy
)


def sonarr_calls(world: World) -> list[Call]:
    """The series, with the episodes of its newest season and their file names."""
    return [
        (tool, {**args, "episodes": True, "season": 2})
        for tool, args in arr_items("sonarr_item", TV)(world)
    ]


def with_episodes(world: World, args: dict[str, Any], data: dict[str, Any]) -> list[Row]:
    return [
        (subject, {**row, "season_episodes": data["season_episodes"]})
        for subject, row in by_copy(world, args, data)
    ]


SONARR = End("sonarr_item: tvdb_id, imdb_id, title, file_name", sonarr_calls, with_episodes)


def _by_tmdb(world: World, _: dict[str, Any], data: dict[str, Any]) -> list[Row]:
    """The items of Maintainerr's list, each about the title that holds its TMDB id."""
    by_id = {t.tmdb: t.key for t in world.titles if t.tmdb is not None}
    return [(by_id[row["tmdb_id"]], row) for row in data["items"] if row["tmdb_id"] in by_id]


MAINTAINERR = End(
    "maintainerr_pending: tmdb_id", one_call("maintainerr_pending", limit=100), _by_tmdb
)
BAZARR_WANTED = End(
    "bazarr_wanted (movies): title",
    one_call("bazarr_wanted", media="movies"),
    titled("items"),
)


def _plex_calls(world: World) -> list[Call]:
    from scenarios.apps_media import library_rows, plex_key

    return [
        ("plex_item", {"rating_key": plex_key(world, r)})
        for r in library_rows(world)
        if r.title.kind == "movie" or r.episode is not None
    ]


def _plex_rows(world: World, _: dict[str, Any], data: dict[str, Any]) -> list[Row]:
    subject = title_of(world, data["item"])
    return [(subject, data)] if subject else []


PLEX_ITEM = End("plex_item: external_ids, title, show", _plex_calls, _plex_rows)


def _find_calls(world: World) -> list[Call]:
    """Ask for each title that is in the library by its name, as an assistant does."""
    return [("stack_find", {"title": t.name}) for t in world.titles if t.kind in ("movie", "show")]


def _find_rows(world: World, _: dict[str, Any], data: dict[str, Any]) -> list[Row]:
    out: list[Row] = []
    for row in data["matches"]:
        subject = title_of(world, row)
        if subject is not None:
            out.append((subject, row))
    return out


STACK_FIND = End("stack_find: id, tmdb_id, tvdb_id, imdb_id, title", _find_calls, _find_rows)


def _mb_calls(tool: str, only: str) -> Callable[[World], list[Call]]:
    def calls(world: World) -> list[Call]:
        from scenarios.apps_media import EMBY, JELLYFIN, library_rows

        d = JELLYFIN if only == "jellyfin" else EMBY
        index = {t.key: n + 1 for n, t in enumerate(world.titles)}
        return [
            (tool, {"item_id": d.ident(index[r.title.key])})
            for r in library_rows(world, only=d.only)
            if r.title.kind == "movie"
        ]

    return calls


def _mb_rows(world: World, _: dict[str, Any], data: dict[str, Any]) -> list[Row]:
    subject = title_of(world, data["item"])
    return [(subject, data)] if subject else []


JELLYFIN_ITEM = End(
    "jellyfin_item: external_ids, title", _mb_calls("jellyfin_item", "jellyfin"), _mb_rows
)
EMBY_ITEM = End("emby_item: external_ids, title", _mb_calls("emby_item", "emby"), _mb_rows)

TRACEARR_HISTORY = End(
    "tracearr_history: tmdb_id, imdb_id, tvdb_id, title",
    one_call("tracearr_history", limit=100),
    titled("items"),
)
TAUTULLI_HISTORY = End(
    "tautulli_history: title", one_call("tautulli_history", limit=100), titled("items")
)
SONARR_HISTORY = End(
    "sonarr_history: release", one_call("sonarr_history", instance=TV, limit=100), titled("items")
)
RADARR_HISTORY = End(
    "radarr_history: release", one_call("radarr_history", instance=HD, limit=100), titled("items")
)
PROWLARR_HISTORY = End(
    "prowlarr_history: release", one_call("prowlarr_history", limit=100), titled("items")
)
AUTOBRR_RELEASES = End(
    "autobrr_releases: name", one_call("autobrr_releases", limit=100), titled("items")
)
SONARR_QUEUE = End("sonarr_queue: release", one_call("sonarr_queue", instance=TV), titled("items"))
RADARR_QUEUE = End("radarr_queue: release", one_call("radarr_queue", instance=UHD), titled("items"))
RADARR_QUEUE_HD = End(
    "radarr_queue: release", one_call("radarr_queue", instance=HD), titled("items")
)
QBIT = End(
    "qbittorrent_torrents: name", one_call("qbittorrent_torrents", limit=100), titled("items")
)
TRANSMISSION = End(
    "transmission_torrents: name", one_call("transmission_torrents", limit=100), titled("items")
)
DELUGE = End("deluge_torrents: name", one_call("deluge_torrents", limit=100), titled("items"))


def arr_file_name(world: World, path: str) -> str:
    """The file name the arr stored for the file that Tdarr holds at ``path``: the same name up to
    its ending, as a transcode can change the ending."""
    from scenarios.apps_arr import _episode_file, _movie_file

    stem = path.rsplit("/", 1)[-1].rsplit(".", 1)[0]
    for copy in world.copies:
        if copy.imported is None:
            continue
        stored = (_movie_file if copy.episode is None else _episode_file)(world, copy)
        name = str(stored["relativePath"]).rsplit("/", 1)[-1]
        if name.rsplit(".", 1)[0] == stem:
            return name
    raise LookupError(f"no arr file for {path}")


def _tdarr_by_name_calls(world: World) -> list[Call]:
    return [("tdarr_file", {"file_name": arr_file_name(world, t.path)}) for t in world.transcodes]


def _tdarr_by_name_rows(world: World, args: dict[str, Any], data: dict[str, Any]) -> list[Row]:
    stem = args["file_name"].rsplit(".", 1)[0]
    found = next(t for t in world.transcodes if t.path.rsplit("/", 1)[-1].startswith(stem))
    return [(found.title, data)]


TDARR_BY_NAME = End("tdarr_file (file_name): file", _tdarr_by_name_calls, _tdarr_by_name_rows)

# The things below are apps, named by the container that runs each.
APP_OF_INSTANCE = {
    "plex": "plex",
    "tv": "sonarr",
    "hd": "radarr-hd",
    "uhd": "radarr-uhd",
    "qbit": "qbittorrent",
    "tdarr": "tdarr",
    "requests": "seerr",
}


def _app_rows(
    items: str, name_key: str, app_of: Callable[[World, str], str | None]
) -> Callable[..., list[Row]]:
    def rows(world: World, _: dict[str, Any], data: dict[str, Any]) -> list[Row]:
        out: list[Row] = []
        for row in data[items]:
            name = row[name_key]
            app = app_of(world, plain(name[0] if isinstance(name, list) else name))
            if app is not None:
                out.append((app, row))
        return out

    return rows


def _monitor_app(world: World, name: str) -> str | None:
    return next((m.watches for m in world.monitors if plain(m.name) == name), None)


def _container_app(world: World, name: str) -> str | None:
    return name if any(c.name == name for c in world.containers) else None


def _instance_app(_: World, name: str) -> str | None:
    return APP_OF_INSTANCE.get(name)


def _host_app(world: World, name: str) -> str | None:
    return next((h.app for h in world.hosts if plain(h.domain) == name), None)


KUMA = End(
    "kuma_status: name",
    one_call("kuma_status", limit=100),
    _app_rows("monitors", "name", _monitor_app),
)
DOCKER = End(
    "docker_containers: name",
    one_call("docker_containers", limit=100),
    _app_rows("containers", "name", _container_app),
)
INSTANCES = End(
    "stack_health: instance, kind",
    one_call("stack_health"),
    _app_rows("instances", "instance", _instance_app),
)
NPM = End(
    "npm_proxy_hosts: domain_names",
    one_call("npm_proxy_hosts", limit=100),
    _app_rows("hosts", "domain_names", _host_app),
)


TAUTULLI_PEOPLE = End(
    "tautulli_history: user",
    one_call("tautulli_history", limit=100),
    person_rows("items", lambda p: p.tautulli),
)
TRACEARR_PEOPLE = End(
    "tracearr_history: user",
    one_call("tracearr_history", limit=100),
    person_rows("items", lambda p: p.tracearr),
)
JELLYFIN_PEOPLE = End(
    "jellyfin_history: user",
    one_call("jellyfin_history", limit=100),
    person_rows("items", lambda p: p.jellyfin),
)
PLEX_PEOPLE = End(
    "plex_sessions: user", one_call("plex_sessions"), person_rows("sessions", lambda p: p.plex)
)


LIDARR_QUEUE = End(
    "lidarr_queue: release", one_call("lidarr_queue", instance=MUSIC), titled("items")
)
NZBGET_QUEUE = End("nzbget_queue: name", one_call("nzbget_queue", limit=100), titled("items"))
SAB_QUEUE = End("sabnzbd_queue: name", one_call("sabnzbd_queue", limit=100), titled("items"))


def usenet_for_both(world: World) -> World:
    """The new episode and the new album are both usenet jobs, so each answer has two things."""
    return usenet_stuck(album_stuck(world))


def everyone_streams(world: World) -> World:
    """All four people stream on Plex at once."""
    titles = (LANTERN, GLASS, HARD, UNSEEN)
    return replace(
        world,
        streams=tuple(
            Stream(titles[n], p.key, "plex", transcode=False) for n, p in enumerate(world.people)
        ),
    )


def episode_in(client: str, name: str) -> Callable[[World], World]:
    """The unimported episode's torrent is in ``client``, and Sonarr's queue says so."""

    def setup(world: World) -> World:
        world = episode_not_imported(world)
        return replace(
            world,
            downloads=tuple(
                replace(d, client=client) if d.episode == (2, 5) else d for d in world.downloads
            ),
            queue=tuple(replace(q, client=name) if q.episode == (2, 5) else q for q in world.queue),
        )

    return setup


def hd_queue_in(client: str) -> Callable[[World], World]:
    def setup(world: World) -> World:
        hard = world.title(HARD)
        return replace(
            world,
            queue=(
                *world.queue,
                QueueItem(
                    HARD, HD, hard.release, "importBlocked", "Not an upgrade", client, "e5" * 20
                ),
            ),
        )

    return setup


class _Glass:
    """Both copies of Glass Meridian, each as its own thing: the HD file and the 4K file."""

    @staticmethod
    def calls(world: World) -> list[Call]:
        return [
            ("radarr_item", {"instance": c.instance, "id": c.arr_id})
            for c in world.copies
            if c.title == GLASS
        ]

    @staticmethod
    def rows(world: World, args: dict[str, Any], data: dict[str, Any]) -> list[Row]:
        return [(f"{GLASS}@{args['instance']}", row) for row in data["items"]]

    @staticmethod
    def plex_calls(world: World) -> list[Call]:
        from scenarios.apps_media import library_rows, plex_key

        return [
            ("plex_item", {"rating_key": plex_key(world, r)})
            for r in library_rows(world)
            if r.title.key == GLASS
        ]

    @staticmethod
    def plex_rows(world: World, args: dict[str, Any], data: dict[str, Any]) -> list[Row]:
        return [(f"{GLASS}@hd", data), (f"{GLASS}@uhd", data)]


RADARR_COPIES = End("radarr_item (hd and uhd): tmdb_id, imdb_id", _Glass.calls, _Glass.rows)
PLEX_VERSIONS = End("plex_item: media[] (two versions)", _Glass.plex_calls, _Glass.plex_rows)

USER_NOTE = (
    "the display name; Seerr shows a person's email when they have no display name, "
    "and MCParr hides emails"
)
PERSON_CODE = "the person code (pn-...), made from the account id of the media server"
OWNER_NOTE = (
    "the person code, except for the server's owner: Plex's own sessions give the owner the local "
    "id 1, which is no person, so the owner's code is null there and Seerr's, Tautulli's and "
    "Tracearr's is not"
)
OWNER_FIX = "give the owner's plex.tv account id in Plex's sessions, which Plex does not do"
USER_FIX = (
    "return the account id Seerr holds for the person (plexId or jellyfinUserId, not secret) "
    "and the "
    "id of the media server's own user in Tautulli, Tracearr and the session lists"
)

LINKS: list[Link] = [
    # --- request
    Link("seerr-radarr", "request to library", SEERR_TITLES, RADARR_HD, "id", "tmdb_id", ""),
    Link(
        "stack-find-radarr",
        "find to library",
        STACK_FIND,
        RADARR_HD,
        "id",
        "tmdb_id and imdb_id of the movie, and the Radarr id",
        "",
    ),
    Link(
        "stack-find-sonarr",
        "find to library",
        STACK_FIND,
        SONARR,
        "id",
        "tvdb_id, imdb_id and the Sonarr id of the series",
        "",
    ),
    Link(
        "stack-find-plex",
        "find to library",
        STACK_FIND,
        PLEX_ITEM,
        {"glass": "id", "hard": "id", "lantern": "id", "paper": "name", "unseen": "id"},
        "the Plex rating key is the id of the match; for a show it is the show's key, and "
        "plex_item is asked for an episode, which has a key of its own",
        "return the show's key (grandparent_rating_key) in plex_item for an episode",
    ),
    Link(
        "maintainerr-radarr",
        "library to cleanup",
        MAINTAINERR,
        RADARR_HD,
        "id",
        "tmdb_id",
        "",
        leaving_soon,
    ),
    Link(
        "bazarr-radarr",
        "library to subtitles",
        BAZARR_WANTED,
        RADARR_HD,
        "name",
        "movie title: Bazarr gives no id of Radarr's",
        "return the Radarr movie id (and Sonarr's series and episode ids) in bazarr_wanted and "
        "bazarr_history",
        subtitles_missing,
    ),
    Link("seerr-sonarr", "request to library", SEERR_TITLES, SONARR, "id", "tvdb_id", ""),
    Link(
        "radarr-seerr-lookup",
        "library to request",
        RADARR_HD,
        SEERR_LOOKUP,
        "id",
        "tmdb_id: seerr_requests takes it as an argument and finds the title's requests",
        "",
    ),
    Link(
        "seerr-plex",
        "request to library item",
        SEERR_TITLES,
        PLEX_ITEM,
        {"glass": "id", "lantern": "id", "paper": "name"},
        "rating_key for a film; for a show Seerr holds the show's key, and plex_item is asked "
        "for an episode, which has a key of its own",
        "return the show's key (grandparent_rating_key) in plex_item for an episode",
    ),
    Link(
        "seerr-jellyfin",
        "request to library item",
        SEERR_TITLES,
        JELLYFIN_ITEM,
        "id",
        "jellyfin_media_id",
        "",
    ),
    Link(
        "seerr-plex-user",
        "request to viewer",
        SEERR_PEOPLE,
        PLEX_PEOPLE,
        {"anna": "none", "ben": "id", "cleo": "id", "dara": "id"},
        OWNER_NOTE,
        OWNER_FIX,
        everyone_streams,
    ),
    Link(
        "seerr-tautulli-user",
        "request to viewer",
        SEERR_PEOPLE,
        TAUTULLI_PEOPLE,
        "id",
        PERSON_CODE,
        "",
    ),
    Link(
        "seerr-tracearr-user",
        "request to viewer",
        SEERR_PEOPLE,
        TRACEARR_PEOPLE,
        "id",
        PERSON_CODE,
        "",
    ),
    Link(
        "seerr-jellyfin-user",
        "request to viewer",
        SEERR_PEOPLE,
        JELLYFIN_PEOPLE,
        {"ben": "name", "cleo": "name"},
        USER_NOTE + " (Jellyfin's user names are lower case)",
        USER_FIX,
    ),
    # --- search and grab
    Link(
        "prowlarr-sonarr",
        "search to grab",
        PROWLARR_HISTORY,
        SONARR_HISTORY,
        "name",
        "release name",
        "return the download id (the torrent hash) in both histories: each app holds it",
    ),
    Link(
        "prowlarr-radarr",
        "search to grab",
        PROWLARR_HISTORY,
        RADARR_HISTORY,
        "name",
        "release name",
        "return the download id (the torrent hash) in both histories: each app holds it",
    ),
    Link(
        "autobrr-sonarr",
        "search to grab",
        AUTOBRR_RELEASES,
        SONARR_HISTORY,
        "name",
        "release name",
        "autobrr's release has the torrent id of its tracker; Sonarr's history holds the same: "
        "return both",
    ),
    Link(
        "autobrr-prowlarr",
        "search to grab",
        AUTOBRR_RELEASES,
        PROWLARR_HISTORY,
        "name",
        "release name",
        "return the indexer's torrent id in both",
    ),
    # --- download
    Link(
        "sonarr-qbit",
        "grab to download",
        SONARR_QUEUE,
        QBIT,
        "id",
        "download: the same code in the arr's queue and in the client's answer",
        "",
        episode_in("qbittorrent", "qBittorrent"),
    ),
    Link(
        "radarr-qbit",
        "grab to download",
        RADARR_QUEUE,
        QBIT,
        "id",
        "download: the same code in the arr's queue and in the client's answer",
        "",
    ),
    Link(
        "sonarr-transmission",
        "grab to download",
        SONARR_QUEUE,
        TRANSMISSION,
        "id",
        "download: the same code in the arr's queue and in the client's answer",
        "",
        episode_in("transmission", "Transmission"),
    ),
    Link(
        "sonarr-deluge",
        "grab to download",
        SONARR_QUEUE,
        DELUGE,
        "id",
        "download: the same code in the arr's queue and in the client's answer",
        "",
        episode_in("deluge", "Deluge"),
    ),
    Link(
        "radarr-transmission",
        "grab to download",
        RADARR_QUEUE_HD,
        TRANSMISSION,
        "id",
        "download: the same code in the arr's queue and in the client's answer",
        "",
        hd_queue_in("Transmission"),
    ),
    Link(
        "sonarr-history-qbit",
        "grab to download",
        SONARR_HISTORY,
        QBIT,
        "id",
        "download: the same code in the arr's queue and in the client's answer",
        "",
    ),
    Link(
        "sonarr-sabnzbd",
        "grab to download",
        SONARR_QUEUE,
        SAB_QUEUE,
        "id",
        "download: the same code in the arr's queue and in the client's answer",
        "",
        usenet_for_both,
    ),
    Link(
        "sonarr-nzbget",
        "grab to download",
        SONARR_QUEUE,
        NZBGET_QUEUE,
        "id",
        "download: the same code in the arr's queue and in the client's answer",
        "",
        nzbget_for_both,
    ),
    Link(
        "radarr-nzbget",
        "grab to download",
        RADARR_QUEUE_HD,
        NZBGET_QUEUE,
        "id",
        "download: the same code in the arr's queue and in the client's answer",
        "",
        nzbget_for_both,
    ),
    Link(
        "lidarr-sabnzbd",
        "grab to download",
        LIDARR_QUEUE,
        SAB_QUEUE,
        "id",
        "download: the same code in the arr's queue and in the client's answer",
        "",
        usenet_for_both,
    ),
    # --- transcode
    Link(
        "radarr-tdarr",
        "import to transcode",
        RADARR_HD,
        TDARR_BY_NAME,
        "name",
        "radarr_item's file_name is tdarr_file's file_name; it finds the file also when a "
        "transcode changed the ending",
        "none that makes an id: two folders can hold a file of one name, and tdarr_file then lists "
        "the matches and picks none",
    ),
    Link(
        "sonarr-tdarr",
        "import to transcode",
        SONARR,
        TDARR_BY_NAME,
        "name",
        "sonarr_item's file_name of an episode (asked with episodes) is tdarr_file's file_name",
        "none that makes an id: two folders can hold a file of one name, and tdarr_file then lists "
        "the matches and picks none",
    ),
    # --- library
    Link("radarr-plex", "import to library", RADARR_HD, PLEX_ITEM, "id", "tmdb and imdb ids", ""),
    Link(
        "sonarr-plex",
        "import to library",
        SONARR,
        PLEX_ITEM,
        "name",
        "the show's name: an episode's Plex ids are its own, not the show's",
        "return the show's ids in plex_item for an episode (its grandparent's guids)",
    ),
    Link(
        "radarr-jellyfin",
        "import to library",
        RADARR_HD,
        JELLYFIN_ITEM,
        "id",
        "tmdb and imdb ids",
        "",
    ),
    Link("radarr-emby", "import to library", RADARR_HD, EMBY_ITEM, "id", "tmdb and imdb ids", ""),
    Link(
        "radarr-hd-uhd",
        "two versions",
        RADARR_HD,
        RADARR_UHD,
        "id",
        "tmdb and imdb ids: the same film, not which copy",
        "",
    ),
    Link(
        "radarr-copies-plex-versions",
        "two versions",
        RADARR_COPIES,
        PLEX_VERSIONS,
        "none",
        "nothing says which of Plex's versions is which Radarr copy",
        "return the arr instance's file id or quality name next to each of Plex's versions",
    ),
    # --- viewer
    Link(
        "radarr-tracearr",
        "library to viewer",
        RADARR_HD,
        TRACEARR_HISTORY,
        {"glass": "id", "hard": "name", "lantern": "id"},
        "tmdb and imdb ids; Tracearr gave none for the film it could not match, so only its name",
        "follow the play's rating_key to plex_item or jellyfin_item, whose ids join Radarr",
    ),
    Link(
        "sonarr-tracearr",
        "library to viewer",
        SONARR,
        TRACEARR_HISTORY,
        "id",
        "tvdb and imdb ids",
        "",
    ),
    Link(
        "plex-tracearr",
        "library to viewer",
        PLEX_ITEM,
        TRACEARR_HISTORY,
        {"glass": "id", "hard": "name", "lantern": "id", "paper": "id"},
        "tmdb and imdb ids for a film, and rating_key for an episode (the show's key is "
        "grandparent_rating_key); the film Hard was played on Jellyfin, so Plex joins it by name",
        "none for a play on another server: follow its rating_key to that server's item tool",
    ),
    Link(
        "jellyfin-tracearr",
        "library to viewer",
        JELLYFIN_ITEM,
        TRACEARR_HISTORY,
        "id",
        "tmdb and imdb ids",
        "",
    ),
    Link(
        "radarr-tautulli",
        "library to viewer",
        RADARR_HD,
        TAUTULLI_HISTORY,
        "name",
        "title; tautulli_history returns no id of the media",
        "return Plex's rating key (and the guids) in tautulli_history",
    ),
    Link(
        "sonarr-tautulli",
        "library to viewer",
        SONARR,
        TAUTULLI_HISTORY,
        "name",
        "the show's name inside the play's title",
        "return Plex's rating key (and the guids) in tautulli_history",
    ),
    Link(
        "plex-tautulli",
        "library to viewer",
        PLEX_ITEM,
        TAUTULLI_HISTORY,
        "name",
        "title; the rating key is in Tautulli's answer but not in MCParr's",
        "return rating_key in tautulli_history",
    ),
    Link(
        "tautulli-tracearr",
        "library to viewer",
        TAUTULLI_HISTORY,
        TRACEARR_HISTORY,
        "name",
        "title",
        "return rating_key in tautulli_history and in tracearr_history",
    ),
    # --- apps
    Link(
        "kuma-docker",
        "monitor to container",
        KUMA,
        DOCKER,
        {
            "plex": "name",
            "qbittorrent": "name",
            "radarr-hd": "none",
            "radarr-uhd": "none",
            "sonarr": "name",
        },
        "the name, when a person gave the monitor the container's name",
        "no addition: a monitor's name is free text; Kuma's metrics carry no group, address or "
        "container",
    ),
    Link(
        "docker-instance",
        "container to MCParr instance",
        DOCKER,
        INSTANCES,
        {
            "plex": "name",
            "qbittorrent": "name",
            "radarr-hd": "none",
            "radarr-uhd": "none",
            "sonarr": "name",
            "tdarr": "name",
        },
        "the container's name against the instance's kind or name",
        "no addition: MCParr holds no host or port of an instance, so a container's port cannot "
        "be matched",
    ),
    Link(
        "kuma-instance",
        "monitor to MCParr instance",
        KUMA,
        INSTANCES,
        {
            "plex": "name",
            "qbittorrent": "name",
            "radarr-hd": "none",
            "radarr-uhd": "none",
            "sonarr": "name",
        },
        "the monitor's name against the instance's kind or name",
        "no addition: a monitor's name is free text",
    ),
    Link(
        "npm-instance",
        "proxy host to app",
        NPM,
        INSTANCES,
        {"plex": "none", "seerr": "name"},
        "the host name, only when it holds the instance's name (8 characters or more)",
        "no addition: MCParr holds no address of an app, and the host's forward address is masked",
    ),
]


# --- the table as people read it ----------------------------------------------------------------

BEGIN, END = (
    "<!-- links:begin (written from tests/scenarios/links.py: a test keeps it in step) -->",
    "<!-- links:end -->",
)


def _join_text(link: Link) -> str:
    if isinstance(link.join, str):
        return f"**{link.join}**"
    groups: dict[str, list[str]] = {}
    for subject, how in link.join.items():
        groups.setdefault(how, []).append(subject)
    return "; ".join(f"**{how}**: {', '.join(names)}" for how, names in sorted(groups.items()))


def render(links: list[Link] | None = None) -> str:
    """The table of links in Markdown, as docs/testing-questions.md shows it."""
    rows = [
        "| Step | From | To | Join | What joins them | The smallest addition |",
        "| --- | --- | --- | --- | --- | --- |",
    ]
    for link in LINKS if links is None else links:
        rows.append(
            f"| {link.step} | `{link.a.label}` | `{link.b.label}` | {_join_text(link)} | "
            f"{link.via} | {link.smallest or 'none needed'} |"
        )
    return "\n".join([BEGIN, "", *rows, "", END])


if __name__ == "__main__":  # pragma: no cover - prints the table for docs/testing-questions.md
    import sys

    sys.stdout.write(render() + "\n")
