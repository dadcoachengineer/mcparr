"""What each tool argument that picks entries must do, in the made-up world's own terms.

A filter that MCParr drops on the way to the app, or an app that ignores, returns everything and
looks fine: a question that checks a fact is there never sees a wrong one beside it. So for each
argument that filters, ``test_filters.py`` asks the tool without it and with each value, and
requires that the answer with it:

* is a true part of the answer without it (every entry is one of the whole answer's entries);
* holds only entries that fit the value (``fits``), and every entry of the whole answer that fits;
* leaves something out for at least one value, or the filter was never shown to filter.

``FILTERS`` says how an entry fits. By default an entry fits when a field of the argument's own
name holds the value. ``UNJUDGED`` names the arguments this cannot judge, with the reason. Every
argument of every tool is in one of the two, so a new tool's argument must be put somewhere.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from typing import Any

from scenarios.apps_clients import QBIT_FILTERS, QBIT_STATE
from scenarios.apps_media import EMBY, JELLYFIN
from scenarios.links import usenet_for_both
from scenarios.world import (
    ANNA,
    BEN,
    DARA,
    GLASS,
    LANTERN,
    UNSEEN,
    Play,
    Request,
    World,
    ago,
    album_stuck,
    crowded,
    download_failed,
    every_state,
    media_disk_full,
    nzbget_for_both,
    one_warning_one_stopped,
    show_stuck_and_one_unmatched,
    stalled_downloads,
    two_films_queued,
)

type Fits = Callable[[World, dict[str, Any], Any], bool]
STRUCTURE = frozenset({"instance", "limit", "offset", "cursor"})


@dataclass(frozen=True)
class Filter:
    tool: str
    argument: str
    holds: str | None = None  # the entry's field that holds the value; the argument's name if None
    fits: Fits | None = None  # how an entry fits a value, when it is not a field's equal
    values: tuple[Any, ...] | None = None  # the values to try; those of the field if None
    contains: bool = False  # the value is a part of the field (a name search)
    world: Callable[[World], World] = crowded
    arguments: dict[str, Any] = field(default_factory=dict)  # asked with the others


def _state_of(world: World, row: dict[str, Any], client: str) -> str | None:
    """The state the world gives the download an entry is about."""
    name = _plain(row.get("name"))
    found = [d.state for d in world.downloads if d.client == client and _plain(d.release) == name]
    return found[0] if found else None


def _plain(value: Any) -> str:
    from scenarios.links import plain

    return plain(value)


def _qbit(world: World, row: dict[str, Any], value: Any) -> bool:
    state = _state_of(world, row, "qbittorrent")
    return state is not None and QBIT_STATE[state] in QBIT_FILTERS[value]


# What Transmission's filter means, in the world's states.
TRANSMISSION_MEANS = {
    "stopped": {"paused"},
    "queued to download": {"queued"},
    "downloading": {"downloading", "stalled"},
    "seeding": {"seeding", "error"},
}
DELUGE_MEANS = {
    "Downloading": {"downloading", "stalled"},
    "Seeding": {"seeding"},
    "Paused": {"paused"},
    "Error": {"error"},
    "Queued": {"queued"},
}


def _transmission(world: World, row: dict[str, Any], value: Any) -> bool:
    return _state_of(world, row, "transmission") in TRANSMISSION_MEANS[value]


def _deluge(world: World, row: dict[str, Any], value: Any) -> bool:
    return _state_of(world, row, "deluge") in DELUGE_MEANS[value]


def _plex_section(world: World, row: dict[str, Any], value: Any) -> bool:
    kind = {1: "movie", 2: "episode"}[value]
    return bool(row["type"] == kind)


def _request_state(world: World, row: dict[str, Any], value: Any) -> bool:
    if value == "available":
        return bool(row["media_status"] == "available")
    if value == "approved":  # approved and not yet there
        return bool(row["status"] == "approved" and row["media_status"] != "available")
    return bool(row["status"] == value)


def _complete_series(world: World, row: dict[str, Any], value: Any) -> bool:
    done = row["episodes"] > 0 and row["episodes_with_files"] == row["episodes"]
    return done is value


def mixed_categories(world: World) -> World:
    """The stalled downloads, with one Transmission torrent in another category."""
    world = stalled_downloads(world)
    seen = False
    downloads = []
    for d in world.downloads:
        if d.client == "transmission" and not seen:
            seen = True
            d = replace(d, category="tv")
        downloads.append(d)
    return replace(world, downloads=tuple(downloads))


def watched_on_both(world: World) -> World:
    """The crowded world, and a second film played on Jellyfin and two films on Emby."""
    plays = (
        Play(LANTERN, ANNA, "jellyfin", ago(days=3), 100),
        Play(GLASS, ANNA, "emby", ago(days=6), 100),
        Play(LANTERN, DARA, "emby", ago(days=2), 100),
    )
    world = crowded(world)
    return replace(world, plays=(*world.plays, *plays))


def _media_item(world: World, row: dict[str, Any], value: Any) -> bool:
    """A stop of the item whose id on its server is ``value``."""
    for dialect in (JELLYFIN, EMBY):
        for index, title in enumerate(world.titles):
            if dialect.ident(index + 1) == value:
                return _plain(title.name) in _plain(row.get("item"))
    return False


def with_a_pending_request(world: World) -> World:
    """Someone asked for a film that nobody approved yet."""
    pending = Request(105, UNSEEN, BEN, "pending", ago(days=1))
    return replace(world, requests=(*world.requests, pending))


FILTERS: tuple[Filter, ...] = (
    Filter(
        "qbittorrent_torrents",
        "filter",
        fits=_qbit,
        values=("downloading", "seeding", "stalled", "errored"),
        world=every_state,
    ),
    Filter("qbittorrent_torrents", "category", world=stalled_downloads),
    Filter("qbittorrent_torrents", "download", world=stalled_downloads),
    Filter(
        "transmission_torrents",
        "filter",
        fits=_transmission,
        values=tuple(TRANSMISSION_MEANS),
        world=every_state,
    ),
    Filter("transmission_torrents", "category", world=mixed_categories),
    Filter("transmission_torrents", "download", world=stalled_downloads),
    Filter(
        "deluge_torrents",
        "state",
        fits=_deluge,
        values=tuple(DELUGE_MEANS),
        world=stalled_downloads,
    ),
    Filter("deluge_torrents", "category", world=stalled_downloads),
    Filter("deluge_torrents", "download", world=stalled_downloads),
    Filter("nzbget_queue", "download", world=nzbget_for_both),
    Filter("sabnzbd_queue", "download", world=usenet_for_both),
    Filter("sabnzbd_queue", "category", world=usenet_for_both),
    Filter("stack_health", "kind"),
    Filter(
        "stack_timeline",
        "kind",
        world=lambda world: download_failed(one_warning_one_stopped(world)),
        arguments={"since": "3d"},
    ),
    Filter("seerr_requests", "tmdb_id"),
    Filter("seerr_requests", "media_type", holds="type", values=("movie", "tv")),
    Filter(
        "seerr_requests",
        "filter",
        fits=_request_state,
        values=("pending", "approved", "available"),
        world=with_a_pending_request,
    ),
    Filter(
        "seerr_requests",
        "search",
        holds="title",
        values=("glass", "LANTERN"),
        contains=True,
    ),
    Filter("seerr_requests", "person"),
    Filter("tracearr_history", "tmdb_id"),
    Filter("tracearr_history", "imdb_id"),
    Filter("tracearr_history", "tvdb_id"),
    Filter("tracearr_history", "user_id"),
    Filter(
        "jellyfin_history",
        "item_id",
        fits=_media_item,
        values=(JELLYFIN.ident(1), JELLYFIN.ident(5)),
        world=watched_on_both,
    ),
    Filter(
        "emby_history",
        "item_id",
        fits=_media_item,
        values=(EMBY.ident(1), EMBY.ident(4)),
        world=watched_on_both,
    ),
    Filter("tracearr_history", "media_type"),
    Filter("tracearr_history", "watched"),
    Filter("tracearr_history", "rating_key"),
    Filter("tracearr_history", "server_id"),
    Filter("tautulli_history", "media_type"),
    Filter(
        "tautulli_history",
        "rating_key",
        values=(501, 502),
        fits=lambda w, row, value: _plain(row.get("title")).startswith(
            w.title({501: "lantern", 502: "glass"}[value]).name.casefold()
        ),
    ),
    Filter(
        "tautulli_history",
        "grandparent_rating_key",
        values=(600,),
        fits=lambda w, row, value: row.get("media_type") == "episode",
    ),
    Filter(
        "tautulli_history",
        "parent_rating_key",
        values=(652,),
        fits=lambda w, row, value: row.get("season") == 2,
    ),
    Filter("tautulli_history", "search", values=("glass", "LANTERN"), holds="title", contains=True),
    Filter("radarr_history", "event", arguments={"instance": "hd"}),
    Filter("radarr_history", "movie_id", arguments={"instance": "hd"}),
    Filter("sonarr_history", "event"),
    Filter("sonarr_queue", "series_id", world=show_stuck_and_one_unmatched),
    Filter("sonarr_queue", "episode_id", world=show_stuck_and_one_unmatched),
    Filter("radarr_queue", "movie_id", arguments={"instance": "hd"}, world=two_films_queued),
    Filter("lidarr_history", "event", values=("grabbed", "downloadImported"), world=album_stuck),
    Filter("docker_containers", "state", world=one_warning_one_stopped),
    Filter("kuma_status", "status", world=media_disk_full),
    Filter("plex_recent", "section_id", fits=_plex_section, values=(1, 2)),
    Filter("tracearr_watched", "media_type", holds="media_type", values=("movie", "episode")),
    Filter("sonarr_series", "status", values=("continuing", "ended")),
    Filter("sonarr_series", "monitored", values=(True, False)),
    Filter("sonarr_series", "complete", fits=_complete_series, values=(True, False)),
)

_PICKS_ONE = "one of id or a name is required: the answer is the match itself, not a list to cut"
_WINDOW = "a window of time on a date that the answer gives only in part: questions ask it"
_NONE_HERE = "the made-up world has none of these, so a filter has nothing to cut"
_ONE_VALUE = "every entry the world has holds one value, so a filter can leave nothing out"
_MEASURE = "a threshold of a measure, not a field of the entries"
_TEXT = "the answer is lines of text, not entries with fields"

_LIBRARY = "judged on its own in tests/test_library_lists.py and tests/test_library_played.py"
_ADDED_ONE_DAY = "the made-up world adds every title on one day, so a window of dates cannot cut"
_ARR_LIBRARY = ("radarr_movies", "sonarr_series", "lidarr_artists")
_MEDIA_LIBRARY = ("emby_library", "jellyfin_library")

UNJUDGED: dict[tuple[str, str], str] = {
    **{
        (t, a): _ADDED_ONE_DAY
        for t in (*_ARR_LIBRARY, *_MEDIA_LIBRARY)
        for a in ("added_since", "added_before")
    },
    **{(t, "min_size_gb"): _MEASURE for t in _ARR_LIBRARY},
    ("radarr_movies", "resolution"): _MEASURE,
    **{(t, a): _LIBRARY for t in _ARR_LIBRARY for a in ("has_file", "sort", "order")},
    **{(t, a): _LIBRARY for t in _MEDIA_LIBRARY for a in ("played", "sort", "type")},
    **{
        (t, "library_id"): "the made-up server has one library, so a filter cannot cut"
        for t in _MEDIA_LIBRARY
    },
    ("autobrr_filters", "id"): "the made-up autobrr has no route for one filter",
    ("autobrr_releases", "push_status"): _ONE_VALUE,
    ("docker_logs", "contains"): _TEXT,
    ("docker_logs", "exclude"): _TEXT,
    ("docker_logs", "lines"): _TEXT,
    ("docker_logs", "since"): _TEXT,
    ("qbittorrent_log", "contains"): _TEXT,
    ("qbittorrent_log", "level"): _TEXT,
    ("qbittorrent_log", "since"): _TEXT,
    ("emby_recent", "library_id"): "the made-up Emby has one library, so a filter cannot cut",
    (
        "jellyfin_recent",
        "library_id",
    ): "the made-up Jellyfin has one library, so a filter cannot cut",
    ("lidarr_calendar", "days_ahead"): _WINDOW,
    ("lidarr_calendar", "days_back"): _WINDOW,
    ("radarr_calendar", "days_ahead"): _WINDOW,
    ("radarr_calendar", "days_back"): _WINDOW,
    ("sonarr_calendar", "days_ahead"): _WINDOW,
    ("sonarr_calendar", "days_back"): _WINDOW,
    ("lidarr_history", "artist_id"): _ONE_VALUE,
    ("lidarr_queue", "artist_id"): _ONE_VALUE,
    ("lidarr_queue", "album_id"): _ONE_VALUE,
    ("sonarr_queue", "season"): "the made-up show has one season in its queue, so a season "
    "cannot cut; test_questions follows a series and an episode",
    ("lidarr_history", "since"): _WINDOW,
    ("radarr_history", "since"): _WINDOW,
    ("sonarr_history", "since"): _WINDOW,
    ("stack_timeline", "since"): _WINDOW,
    ("sonarr_history", "series_id"): _ONE_VALUE,
    ("tracearr_history", "since"): _WINDOW,
    ("tracearr_history", "until"): _WINDOW,
    ("lidarr_item", "albums"): "adds the albums to one artist's answer: a shape, not a cut",
    ("lidarr_item", "album"): _PICKS_ONE,
    ("lidarr_item", "id"): _PICKS_ONE,
    ("lidarr_item", "name"): _PICKS_ONE,
    ("radarr_item", "id"): _PICKS_ONE,
    ("radarr_item", "title"): _PICKS_ONE,
    ("sonarr_item", "id"): _PICKS_ONE,
    ("sonarr_item", "title"): _PICKS_ONE,
    ("sonarr_item", "episodes"): "adds a season's episodes to one series' answer: a shape",
    ("sonarr_item", "season"): "picks the season whose episodes are added: a shape",
    ("lidarr_missing", "artist_id"): _NONE_HERE,
    ("lidarr_missing", "name"): _NONE_HERE,
    ("radarr_missing", "movie_id"): _NONE_HERE,
    ("radarr_missing", "title"): _NONE_HERE,
    ("sonarr_missing", "series_id"): _NONE_HERE,
    ("sonarr_missing", "title"): _NONE_HERE,
    ("npm_certificates", "only_unused"): _ONE_VALUE,
    ("npm_proxy_hosts", "search"): "a text found in a list of names: questions ask it",
    ("nzbget_history", "download"): _NONE_HERE,
    ("nzbget_history", "outcome"): _NONE_HERE,
    ("nzbget_messages", "kind"): _NONE_HERE,
    ("prowlarr_history", "event"): _ONE_VALUE,
    ("qbittorrent_torrents", "past_goal"): "reads every torrent and cuts by a goal, not a field",
    ("sabnzbd_history", "category"): _ONE_VALUE,
    ("sabnzbd_history", "download"): _ONE_VALUE,
    ("sabnzbd_history", "failed_only"): _ONE_VALUE,
    ("sabnzbd_warnings", "since_hours"): _NONE_HERE,
    ("tdarr_failed", "check"): _NONE_HERE,
    ("bazarr_wanted", "media"): "chooses the list (episodes or movies): the two answers are lists "
    "of different things, and neither is a part of the other",
    ("bazarr_history", "media"): "chooses the list (episodes or movies): the two answers are lists "
    "of different things, and neither is a part of the other",
    ("maintainerr_pending", "collection_id"): _ONE_VALUE,
    ("tdarr_file", "file_name"): _PICKS_ONE,
    ("tdarr_file", "file_path"): _PICKS_ONE,
    ("tdarr_job", "jobs"): _MEASURE,
    ("tdarr_job", "lines"): _TEXT,
    ("tdarr_missing_video", "files"): _MEASURE,
    ("tdarr_missing_video", "frame_percent_below"): _MEASURE,
    ("tdarr_missing_video", "rate_percent_below"): _MEASURE,
    ("tdarr_queue", "library"): "one library of two, by id or name: the answer is its record",
    ("tdarr_stats", "library"): "one library of two, by id or name: the answer is its record",
    (
        "tautulli_history",
        "person",
    ): "a code, not a field of the entries: test_people.py judges it against the plays' codes",
    ("tracearr_violations", "acknowledged"): _NONE_HERE,
    ("tracearr_violations", "severity"): _NONE_HERE,
    ("tracearr_violations", "since"): _NONE_HERE,
    ("tracearr_violations", "until"): _NONE_HERE,
    (
        "tracearr_history",
        "person",
    ): "it gives all of the Tracearr user's plays, other accounts too: test_people.py judges it",
    ("tracearr_violations", "person"): _NONE_HERE,
    ("tracearr_violations", "user_id"): _NONE_HERE,
    ("tracearr_violations", "violation_id"): _NONE_HERE,
    ("tracearr_watched", "days"): _WINDOW,
    ("tracearr_watched", "person"): _ONE_VALUE,
    ("tracearr_watched", "user_id"): _ONE_VALUE,
    ("tracearr_watched", "min_state"): _ONE_VALUE,
    ("tracearr_watched", "sort"): "an order, not a cut",
    ("tracearr_watched", "view"): "swaps one list for another: a shape",
}
