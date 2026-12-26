"""The made-up stack every scenario test reads: one place for the truth, as plain data.

Every app in ``apps.py`` shows its own part of this world in its own words. A question's situation
(``questions.py``) is a change to a copy of it, made with :func:`dataclasses.replace`. Nothing here
is real: names are invented, addresses are from the documentation ranges, and every time is a fixed
distance from :data:`NOW`.

To add a title, a person, a download or a disk, add it to :func:`build_world`. An app that should
see it reads it in ``apps.py``; if a new way to join two apps appears, add a row to ``links.py``.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field, replace
from datetime import UTC, datetime, timedelta

NOW = datetime(2026, 12, 24, 12, 0, 0, tzinfo=UTC)


def ago(*, days: float = 0, hours: float = 0, minutes: float = 0) -> datetime:
    """A moment before :data:`NOW`."""
    return NOW - timedelta(days=days, hours=hours, minutes=minutes)


def iso(moment: datetime) -> str:
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def epoch(moment: datetime) -> int:
    return int(moment.timestamp())


@dataclass(frozen=True)
class Person:
    """One person, with the name each app shows for them (a name an app hides is ``None``)."""

    key: str
    seerr: str  # Seerr's display name; it falls back to the email, which MCParr hides
    email: str
    plex: str
    jellyfin: str
    tautulli: str
    tracearr: str
    # The plex.tv account id: Seerr, Tautulli, Tracearr and Plex's sessions all know it.
    plex_id: int = 0


@dataclass(frozen=True)
class Title:
    """A movie, a show or an album, with the ids each app knows it by."""

    key: str
    kind: str  # movie, show, album
    name: str
    year: int
    tmdb: int | None = None
    tvdb: int | None = None
    imdb: str | None = None
    # The release name a download of it carries: how a download client knows it.
    release: str = ""
    size_gb: float = 0.0


@dataclass(frozen=True)
class Copy:
    """One file of a title in an arr instance (a movie in HD and in 4K has two copies)."""

    title: str  # Title.key
    instance: str  # the arr instance holding it: hd, uhd, tv
    arr_id: int
    quality: str
    size_gb: float
    imported: datetime | None  # None: not on disk
    monitored: bool = True
    episode: tuple[int, int] | None = None  # (season, episode) of a show's file


@dataclass(frozen=True)
class Request:
    id: int
    title: str
    person: str
    status: str  # pending, approved, available, declined
    created: datetime
    is4k: bool = False


@dataclass(frozen=True)
class Grab:
    """A release an arr instance sent to a download client."""

    title: str
    instance: str
    release: str
    when: datetime
    indexer: str
    client: str  # qbittorrent, transmission, deluge
    episode: tuple[int, int] | None = None


@dataclass(frozen=True)
class Download:
    """A torrent in a download client."""

    release: str
    title: str
    client: str  # qbittorrent, transmission, deluge
    state: str  # seeding, downloading, stalled, queued, error, paused
    progress: float  # 0..1
    size_gb: float
    category: str
    added: datetime
    hash: str  # the torrent's own id; MCParr's tools do not return it
    error: str = ""
    episode: tuple[int, int] | None = None


@dataclass(frozen=True)
class QueueItem:
    """A row of an arr instance's queue: what it waits for, or cannot import."""

    title: str
    instance: str
    release: str
    state: str  # downloading, importPending, importBlocked
    message: str
    client: str
    download_hash: str
    episode: tuple[int, int] | None = None
    unmatched: bool = False  # the app cannot match the download to a title in its library


@dataclass(frozen=True)
class Failure:
    """A download an arr gave up on: its history says downloadFailed, with the app's own words."""

    instance: str
    title: str
    release: str
    when: datetime
    message: str
    episode: tuple[int, int] | None = None
    download_hash: str = ""


@dataclass(frozen=True)
class Play:
    """One person watching one title, on one media server."""

    title: str
    person: str
    server: str  # plex, jellyfin, emby
    when: datetime
    percent: int
    version: str = ""  # which copy: hd or uhd
    episode: tuple[int, int] | None = None


@dataclass(frozen=True)
class Stream:
    """A session playing right now."""

    title: str
    person: str
    server: str
    transcode: bool
    reason: str = ""


@dataclass(frozen=True)
class Disk:
    path: str  # the folder an arr app shows
    label: str
    total_gb: int
    used_gb: int


@dataclass(frozen=True)
class Container:
    name: str
    image: str
    state: str  # running, restarting, exited
    healthy: bool
    restarts: int
    started: datetime
    log: tuple[tuple[datetime, str], ...] = ()


@dataclass(frozen=True)
class Monitor:
    name: str
    kind: str  # http, push
    up: bool
    group: str = ""
    watches: str = ""  # the app or container it watches, by name
    note: str = ""  # what its check says; Uptime Kuma's metrics carry none of it


@dataclass(frozen=True)
class NightlyJob:
    name: str
    ran: datetime
    ok: bool
    note: str = ""


@dataclass(frozen=True)
class Indexer:
    id: int
    name: str
    up: bool = True


@dataclass(frozen=True)
class Transcode:
    """A file Tdarr has worked on, or waits to."""

    title: str
    path: str
    state: str  # queued, working, done, error
    codec_from: str = ""
    codec_to: str = ""
    error: str = ""
    # The lines of the report of the job that did it (none: Tdarr kept no report).
    report: tuple[str, ...] = ()


@dataclass(frozen=True)
class Mark:
    """A user's played mark on a media server: set by hand or by a play no history holds."""

    server: str  # jellyfin or emby
    title: str
    person: str
    episode: tuple[int, int] | None = None
    copy: int = 0  # 0 is the item in the library's first folder, 1 the same film in a second one


@dataclass(frozen=True)
class Subtitle:
    """A subtitle Bazarr is missing, or has fetched."""

    title: str
    language: str
    episode: tuple[int, int] | None = None
    provider: str = ""  # set for one that was fetched
    when: datetime | None = None
    upgradable: bool = False


@dataclass(frozen=True)
class Leaving:
    """A title in a Maintainerr collection that its worker will delete."""

    title: str
    added: datetime
    days: int = 30  # the collection's window: the item is due ``days`` after it was added


@dataclass(frozen=True)
class ProxyHost:
    domain: str
    app: str  # the app behind it, by name
    port: int
    cert_days: int  # days until the certificate runs out
    enabled: bool = True


@dataclass(frozen=True)
class Trouble:
    """What is wrong with a usenet client as a whole, not with one job in it. A pause is ``no``,
    ``timer`` (it resumes by itself) or ``hand`` (no timer)."""

    sab_paused: str = "no"
    sab_servers: str = (
        "on"  # on, none (no news server switched on), blocked, unreadable (a read fails)
    )
    sab_disk: str = "free"  # free, full, unreadable (free 0 of a disk of size 0)
    nzbget_paused: str = "no"
    nzbget_servers: str = "on"  # on, none
    nzbget_disk: str = "free"  # free, full, unreadable


@dataclass(frozen=True)
class World:
    people: tuple[Person, ...] = ()
    titles: tuple[Title, ...] = ()
    copies: tuple[Copy, ...] = ()
    requests: tuple[Request, ...] = ()
    grabs: tuple[Grab, ...] = ()
    downloads: tuple[Download, ...] = ()
    queue: tuple[QueueItem, ...] = ()
    failures: tuple[Failure, ...] = ()
    plays: tuple[Play, ...] = ()
    streams: tuple[Stream, ...] = ()
    disks: tuple[Disk, ...] = ()
    containers: tuple[Container, ...] = ()
    monitors: tuple[Monitor, ...] = ()
    jobs: tuple[NightlyJob, ...] = ()
    indexers: tuple[Indexer, ...] = ()
    transcodes: tuple[Transcode, ...] = ()
    hosts: tuple[ProxyHost, ...] = ()
    # What an app reports about itself: warnings of an arr instance, by instance name.
    warnings: dict[str, str] = field(default_factory=dict)
    # What the media servers have scanned: a title's key, or ``paper:2:5`` for a show's episode
    # (a file on disk that is not here is not yet in their libraries).
    scanned: frozenset[str] = frozenset()
    # The played marks users hold on Jellyfin and Emby, beyond those their plays give.
    marks: tuple[Mark, ...] = ()
    # A user the server lists whose read of an item answers an empty list (a library hidden from
    # them): (server, person).
    blind_users: frozenset[tuple[str, str]] = frozenset()
    # A title a media server holds that its usual list leaves out: (server, title).
    also_on: frozenset[tuple[str, str]] = frozenset()
    # The same film in a second folder of that server: (server, title).
    second_copies: frozenset[tuple[str, str]] = frozenset()
    # Albums Lidarr has searched for (a title's key): its last search was two days ago.
    searched: frozenset[str] = frozenset()
    # Users a server counts but does not list (Emby's total is higher than its list).
    unlisted_users: int = 0
    # People whose Seerr account is a local one, with no media server account: their requests
    # have no person code, though their plays do.
    local_requesters: frozenset[str] = frozenset()
    # Bazarr: the subtitles missing, and those it fetched. Maintainerr: what it will delete.
    subtitles_missing: tuple[Subtitle, ...] = ()
    subtitles_found: tuple[Subtitle, ...] = ()
    leaving: tuple[Leaving, ...] = ()
    trouble: Trouble = Trouble()
    # What qBittorrent holds in its own log: (severity word, when, message), oldest first.
    qbit_log: tuple[tuple[str, datetime, str], ...] = ()

    def person(self, key: str) -> Person:
        return next(p for p in self.people if p.key == key)

    def title(self, key: str) -> Title:
        return next(t for t in self.titles if t.key == key)


def episode_key(title: str, episode: tuple[int, int]) -> str:
    return f"{title}:{episode[0]}:{episode[1]}"


# The keys the questions and links name.
ANNA, BEN, CLEO, DARA = "anna", "ben", "cleo", "dara"
LANTERN, PAPER, QUIET, GLASS, HARD, UNSEEN = (
    "lantern",
    "paper",
    "quiet",
    "glass",
    "hard",
    "unseen",
)
# The arr instances the world has: two of Radarr (HD and 4K), one of Sonarr.
HD, UHD, TV = "hd", "uhd", "tv"
# The Lidarr instance, and the album that is out but not on disk.
MUSIC = "music"
SECOND = "second"


def build_world() -> World:
    people = (
        Person(
            ANNA, "Anna", "anna@example.com", "Anna R", "anna", "Anna R", "Anna R", plex_id=43100001
        ),
        Person(BEN, "Ben", "ben@example.com", "Ben", "ben", "Ben", "Ben", plex_id=43100002),
        Person(CLEO, "Cleo", "cleo@example.com", "Cleo", "cleo", "Cleo", "Cleo", plex_id=43100003),
        # Seerr shows the email when a person has no display name: MCParr hides emails.
        Person(
            DARA,
            "dara@example.com",
            "dara@example.com",
            "Dara",
            "dara",
            "Dara",
            "Dara",
            plex_id=43100004,
        ),
    )
    titles = (
        Title(
            LANTERN,
            "movie",
            "Lantern Harbor",
            2022,
            tmdb=910001,
            imdb="tt9100011",
            release="Lantern.Harbor.2022.1080p.WEB-DL.DDP5.1.H264-EXAMPLE",
            size_gb=9.0,
        ),
        Title(
            PAPER,
            "show",
            "Paper Lanterns",
            2020,
            tmdb=82001,
            tvdb=780001,
            imdb="tt9200021",
            release="Paper.Lanterns.S02E05.1080p.WEB-DL.DDP5.1.H264-EXAMPLE",
            size_gb=2.4,
        ),
        Title(
            QUIET,
            "album",
            "Quiet Rivers",
            2024,
            release="The.Example.Band-Quiet.Rivers-2024-FLAC-EXAMPLE",
            size_gb=0.4,
        ),
        Title(
            GLASS,
            "movie",
            "Glass Meridian",
            2020,
            tmdb=910002,
            imdb="tt9100022",
            release="Glass.Meridian.2020.2160p.UHD.BluRay.REMUX-EXAMPLE",
            size_gb=38.0,
        ),
        # A name with accents, an ampersand, a colon and a bracket: names rarely join it.
        Title(
            HARD,
            "movie",
            "Åsa & the Crème Brûlée: Director's Cut [2021]",
            2021,
            tmdb=910003,
            imdb="tt9100033",
            release="Asa.and.the.Creme.Brulee.Directors.Cut.2021.1080p.BluRay.x264-EXAMPLE",
            size_gb=12.0,
        ),
        Title(
            UNSEEN,
            "movie",
            "Silent Orchard",
            2018,
            tmdb=910004,
            imdb="tt9100044",
            release="Silent.Orchard.2018.1080p.BluRay.x264-EXAMPLE",
            size_gb=24.0,
        ),
        # An album that is out and monitored in Lidarr, with no file yet.
        Title(
            SECOND,
            "album",
            "Second Record",
            2026,
            release="The.Example.Band-Second.Record-2026-FLAC-EXAMPLE",
            size_gb=0.5,
        ),
    )
    copies = (
        Copy(QUIET, MUSIC, 70, "FLAC", 0.4, ago(days=9)),
        Copy(LANTERN, HD, 11, "WEBDL-1080p", 9.0, ago(days=12)),
        Copy(GLASS, HD, 21, "Bluray-1080p", 9.0, ago(days=60)),
        Copy(GLASS, UHD, 3, "Remux-2160p", 38.0, ago(days=2)),
        Copy(HARD, HD, 41, "Bluray-1080p", 12.0, ago(days=30)),
        Copy(UNSEEN, HD, 31, "Bluray-1080p", 24.0, ago(days=200)),
        *(
            Copy(PAPER, TV, 7, "WEBDL-1080p", 2.4, ago(days=7 * (5 - n) + 1.4), episode=(2, n))
            for n in range(1, 5)
        ),
        Copy(PAPER, TV, 7, "WEBDL-1080p", 2.4, ago(hours=30), episode=(2, 5)),
    )
    requests = (
        Request(101, LANTERN, ANNA, "available", ago(days=14)),
        Request(102, PAPER, BEN, "available", ago(days=60)),
        Request(103, GLASS, CLEO, "available", ago(days=70)),
        Request(104, GLASS, DARA, "available", ago(days=3), is4k=True),
    )
    grabs = (
        Grab(
            LANTERN, HD, titles[0].release, ago(days=12, hours=1), "Example Indexer", "qbittorrent"
        ),
        Grab(
            PAPER,
            TV,
            titles[1].release,
            ago(hours=31),
            "Example Indexer",
            "qbittorrent",
            episode=(2, 5),
        ),
        Grab(HARD, HD, titles[4].release, ago(days=30, hours=1), "Other Indexer", "transmission"),
        Grab(QUIET, MUSIC, titles[2].release, ago(days=9, hours=1), "Example Indexer", "deluge"),
    )
    downloads = (
        Download(
            titles[0].release,
            LANTERN,
            "qbittorrent",
            "seeding",
            1.0,
            9.0,
            "movies",
            ago(days=12, hours=1),
            "a1" * 20,
        ),
        Download(
            titles[1].release,
            PAPER,
            "qbittorrent",
            "seeding",
            1.0,
            2.4,
            "tv",
            ago(hours=31),
            "b2" * 20,
            episode=(2, 5),
        ),
        Download(
            titles[3].release,
            GLASS,
            "qbittorrent",
            "downloading",
            0.62,
            38.0,
            "movies-4k",
            ago(hours=5),
            "c3" * 20,
        ),
        Download(
            titles[2].release,
            QUIET,
            "deluge",
            "seeding",
            1.0,
            0.4,
            "music",
            ago(days=9),
            "d4" * 20,
        ),
        Download(
            titles[4].release,
            HARD,
            "transmission",
            "seeding",
            1.0,
            12.0,
            "movies",
            ago(days=30, hours=1),
            "e5" * 20,
        ),
        Download(
            titles[5].release,
            UNSEEN,
            "transmission",
            "seeding",
            1.0,
            24.0,
            "movies",
            ago(days=200),
            "f7" * 20,
        ),
        Download(
            "Old.Documentary.1999.720p.HDTV.x264-EXAMPLE",
            "",
            "deluge",
            "queued",
            0.0,
            4.0,
            "movies",
            ago(days=1),
            "f6" * 20,
        ),
    )
    plays = (
        Play(LANTERN, ANNA, "plex", ago(days=5), 38),
        Play(LANTERN, CLEO, "plex", ago(days=4), 100),
        Play(PAPER, BEN, "plex", ago(days=1), 100, episode=(2, 4)),
        Play(GLASS, BEN, "plex", ago(days=20), 100, version="hd"),
        Play(GLASS, CLEO, "plex", ago(days=10), 100, version="hd"),
        Play(GLASS, CLEO, "plex", ago(days=1), 100, version="uhd"),
        Play(HARD, BEN, "jellyfin", ago(days=15), 100),
        Play(HARD, CLEO, "jellyfin", ago(days=8), 100),
    )
    disks = (
        Disk("/media", "media", 10_000, 6_200),
        Disk("/", "system", 100, 30),
    )
    containers = (
        Container("plex", "example/plex:1.42.1.10060", "running", True, 0, ago(days=9)),
        Container("sonarr", "example/sonarr:4.0.20.3014", "running", True, 0, ago(days=9)),
        Container("radarr-hd", "example/radarr:5.14.0.9383", "running", True, 0, ago(days=9)),
        Container("radarr-uhd", "example/radarr:5.14.0.9383", "running", True, 0, ago(days=9)),
        Container("qbittorrent", "example/qbittorrent:5.0.2", "running", True, 0, ago(days=9)),
        Container("tdarr", "example/tdarr:2.30.01", "running", True, 0, ago(days=9)),
    )
    monitors = (
        Monitor("Plex", "http", True, "Media Services", watches="plex"),
        Monitor("Sonarr", "http", True, "Media Services", watches="sonarr"),
        Monitor("Radarr HD", "http", True, "Media Services", watches="radarr-hd"),
        Monitor("Radarr 4K", "http", True, "Media Services", watches="radarr-uhd"),
        Monitor("qBittorrent", "http", True, "Media Services", watches="qbittorrent"),
        Monitor("Disk check media", "push", True, "Media Services", watches="/media"),
    )
    jobs = (NightlyJob("qbit_manage", ago(hours=9), True, "Run finished"),)
    indexers = (Indexer(51, "Example Indexer"), Indexer(52, "Other Indexer"))
    transcodes = (
        Transcode(
            PAPER,
            "/media/tv/Paper Lanterns/Season 2/Paper Lanterns - S02E04 - Chapter 4 WEBDL-1080p.mkv",
            "done",
            "h264",
            "hevc",
        ),
        Transcode(
            UNSEEN,
            "/media/movies/Silent Orchard (2018)/Silent Orchard (2018) Bluray-1080p.mkv",
            "queued",
            "h264",
            "hevc",
        ),
    )
    queue = (
        QueueItem(
            GLASS,
            UHD,
            titles[3].release,
            "downloading",
            "",
            "qBittorrent",
            "c3" * 20,
        ),
    )
    hosts = (
        ProxyHost("plex.example.com", "plex", 32400, 60),
        ProxyHost("requests.example.com", "seerr", 5055, 25),
    )
    return World(
        people=people,
        titles=titles,
        copies=copies,
        requests=requests,
        grabs=grabs,
        downloads=downloads,
        queue=queue,
        plays=plays,
        disks=disks,
        containers=containers,
        monitors=monitors,
        jobs=jobs,
        indexers=indexers,
        transcodes=transcodes,
        hosts=hosts,
        # One quiet warning: qBittorrent's log is never empty for long.
        qbit_log=(("warning", ago(days=1), "Failed to update tracker list. Reason: timed out"),),
        scanned=frozenset(
            [t.key for t in titles if t.key != SECOND]
            + [episode_key(PAPER, (2, n)) for n in range(1, 6)]
        ),
    )


# --- situations: a change to a copy of the world, named for what it makes true --------------------

EPISODE = (2, 5)


def _without_episode_copy(world: World) -> World:
    return replace(world, copies=tuple(c for c in world.copies if c.episode != EPISODE))


def _download_of_episode(world: World, **changes: object) -> tuple[Download, ...]:
    return tuple(
        replace(d, **changes) if d.episode == EPISODE else d  # type: ignore[arg-type]
        for d in world.downloads
    )


def episode_stuck(world: World) -> World:
    """The new episode's torrent has stalled at 31 percent; Sonarr waits for it."""
    world = _without_episode_copy(world)
    release = world.title(PAPER).release
    return replace(
        world,
        downloads=_download_of_episode(
            world, state="stalled", progress=0.31, added=ago(days=3), category="tv"
        ),
        queue=(
            *world.queue,
            QueueItem(PAPER, TV, release, "downloading", "", "qBittorrent", "b2" * 20, EPISODE),
        ),
        scanned=world.scanned - {episode_key(PAPER, EPISODE)},
    )


def episode_not_imported(world: World) -> World:
    """The torrent is done, but Sonarr cannot match the files to the episode."""
    world = _without_episode_copy(world)
    release = world.title(PAPER).release
    return replace(
        world,
        queue=(
            *world.queue,
            QueueItem(
                PAPER,
                TV,
                release,
                "importBlocked",
                "No files found are eligible for import",
                "qBittorrent",
                "b2" * 20,
                EPISODE,
            ),
        ),
        scanned=world.scanned - {episode_key(PAPER, EPISODE)},
    )


def episode_not_scanned(world: World) -> World:
    """Sonarr imported the episode, but the media servers have not scanned it yet."""
    return replace(world, scanned=world.scanned - {episode_key(PAPER, EPISODE)})


def media_disk_full(world: World) -> World:
    """The media disk is at 95 percent, the system disk at 30; the disk check monitor is red."""
    disks = tuple(replace(d, used_gb=9_500) if d.label == "media" else d for d in world.disks)
    monitors = tuple(
        replace(m, up=False, note="the media disk is over the limit of 90 percent")
        if m.name == "Disk check media"
        else m
        for m in world.monitors
    )
    return replace(world, disks=disks, monitors=monitors)


def one_warning_one_stopped(world: World) -> World:
    """Radarr (HD) warns that its indexers fail, and the qBittorrent container is stopped."""
    containers = tuple(
        replace(c, state="exited", healthy=False) if c.name == "qbittorrent" else c
        for c in world.containers
    )
    monitors = tuple(replace(m, up=False) if m.name == "qBittorrent" else m for m in world.monitors)
    return replace(
        world,
        containers=containers,
        monitors=monitors,
        warnings={**world.warnings, HD: "Indexers unavailable due to failures: Other Indexer"},
        indexers=tuple(replace(i, up=False) if i.id == 2 else i for i in world.indexers),
    )


def busy_evening(world: World) -> World:
    """Two people stream (one transcodes), a 4K download runs, and Tdarr is working a file."""
    transcodes = tuple(
        replace(t, state="working") if t.title == UNSEEN else t for t in world.transcodes
    )
    return replace(
        world,
        streams=(
            Stream(GLASS, CLEO, "plex", transcode=True, reason="The video codec is not supported"),
            Stream(LANTERN, BEN, "jellyfin", transcode=False),
        ),
        transcodes=transcodes,
    )


def buffering_living_room(world: World) -> World:
    """One person transcodes on Emby, another plays directly on Jellyfin."""
    return replace(
        world,
        streams=(
            Stream(GLASS, CLEO, "emby", transcode=True, reason="The audio codec is not supported"),
            Stream(LANTERN, BEN, "jellyfin", transcode=False),
        ),
    )


def stalled_downloads(world: World) -> World:
    """One torrent stalled in Transmission, one in Deluge, one queued, and the rest fine."""
    return replace(
        world,
        downloads=(
            *world.downloads,
            Download(
                "Stalled.Concert.2019.1080p.WEB-DL-EXAMPLE",
                "",
                "transmission",
                "stalled",
                0.12,
                6.0,
                "movies",
                ago(days=6),
                "a7" * 20,
            ),
            Download(
                "Stalled.Series.S01.1080p.WEB-DL-EXAMPLE",
                "",
                "deluge",
                "error",
                0.4,
                20.0,
                "tv",
                ago(days=4),
                "a8" * 20,
                error="Tracker gave an error: Unregistered torrent",
            ),
        ),
    )


def marked_played_by_hand(world: World) -> World:
    """Silent Orchard is on both media servers and in no history. Cleo marked it played on
    Jellyfin and Ben on Emby, Emby holds a second copy that nobody marked, and on Jellyfin one
    user is not allowed to see the film."""
    return replace(
        world,
        marks=(
            Mark("jellyfin", UNSEEN, CLEO),
            Mark("emby", UNSEEN, BEN),
            Mark("emby", GLASS, CLEO),
        ),
        also_on=frozenset({("jellyfin", UNSEEN), ("emby", UNSEEN)}),
        second_copies=frozenset({("emby", UNSEEN), ("emby", GLASS)}),
        blind_users=frozenset({("jellyfin", ANNA)}),
    )


def album_played(world: World) -> World:
    """Cleo played the first album twice, once in full and once to 40 percent."""
    return replace(
        world,
        plays=(
            *world.plays,
            Play(QUIET, CLEO, "plex", ago(days=3), 100),
            Play(QUIET, CLEO, "plex", ago(days=1), 40),
        ),
    )


def nzbget_history_filled(world: World) -> World:
    """NZBGet has finished two jobs: one good (SUCCESS/ALL), one that failed its health check."""
    done = Download(
        "Old.Show.S01.1080p.WEB-DL-EXAMPLE", "", "nzbget", "seeding", 1.0, 3.0, "tv",
        ago(days=3), "d1" * 20,
    )  # fmt: skip
    failed = Download(
        "Bad.Movie.2001.1080p.WEB-DL-EXAMPLE", "", "nzbget", "error", 0.0, 3.0, "movies",
        ago(days=2), "d2" * 20, error="Health 40 percent",
    )  # fmt: skip
    return replace(world, downloads=(*world.downloads, done, failed))


COPPER = "copper"
COPPER_PATH = "/media/movies/Copper Tide (2025)/Copper Tide (2025) WEBDL-1080p.mkv"


def traced_title(world: World) -> World:
    """One new film that went all the way through: Radarr grabbed it from an indexer, autobrr saw
    its release, qBittorrent holds the torrent (the same download code as Radarr's history),
    Radarr imported the file as .mp4, and Tdarr converted it to .mkv in a job that kept its
    report."""
    title = Title(
        COPPER,
        "movie",
        "Copper Tide",
        2025,
        tmdb=910005,
        imdb="tt9100051",
        release="Copper.Tide.2025.1080p.WEB-DL.DDP5.1.H264-EXAMPLE",
        size_gb=11.0,
    )
    when = ago(days=3, hours=2)
    return replace(
        world,
        titles=(*world.titles, title),
        copies=(*world.copies, Copy(COPPER, HD, 61, "WEBDL-1080p", 11.0, ago(days=3))),
        grabs=(
            *world.grabs,
            Grab(COPPER, HD, title.release, when, "Example Indexer", "qbittorrent"),
        ),
        downloads=(
            *world.downloads,
            Download(
                title.release,
                COPPER,
                "qbittorrent",
                "seeding",
                1.0,
                11.0,
                "movies",
                when,
                "f5" * 20,
            ),
        ),
        transcodes=(
            *world.transcodes,
            Transcode(
                COPPER,
                COPPER_PATH,
                "done",
                "h264",
                "hevc",
                report=(
                    "Job started: Transcode",
                    "Input: Copper Tide (2025) WEBDL-1080p.mp4 (container mp4, codec h264)",
                    "Output: Copper Tide (2025) WEBDL-1080p.mkv (container mkv, codec hevc)",
                    "Transcode succeeded",
                ),
            ),
        ),
    )


STUCK_SHOW = "Stuck.Show.S01.1080p.WEB-DL-EXAMPLE"
STUCK_FILM = "Stuck.Film.2018.1080p.WEB-DL-EXAMPLE"


def downloads_everywhere(world: World) -> World:
    """A job in SABnzbd and one in NZBGet that are downloading, and one torrent stalled in
    qBittorrent and the same in Deluge. None belongs to a title the arrs know."""
    jobs = (
        Download(
            "Quiet.Docs.S01.1080p.WEB-DL-EXAMPLE", "", "sabnzbd", "downloading", 0.2, 4.0, "tv",
            ago(hours=5), "SABnzbd_nzo_quiet0001",
        ),
        Download(
            "Plain.Film.2017.1080p.WEB-DL-EXAMPLE", "", "nzbget", "downloading", 0.6, 9.0,
            "movies", ago(hours=3), "e3" * 20,
        ),
        Download(STUCK_SHOW, "", "qbittorrent", "stalled", 0.15, 6.0, "tv", ago(days=2), "e1" * 20),
        Download(STUCK_FILM, "", "deluge", "stalled", 0.15, 8.0, "movies", ago(days=2), "e2" * 20),
    )  # fmt: skip
    return replace(world, downloads=(*world.downloads, *jobs))


def in_trouble(**changes: str) -> Callable[[World], World]:
    """The downloads of ``downloads_everywhere``, and the usenet clients in the trouble given."""

    def setup(world: World) -> World:
        world = downloads_everywhere(world)
        return replace(world, trouble=replace(world.trouble, **changes))

    return setup


def download_failed(world: World) -> World:
    """Radarr (HD) gave up on a grab of Hard Reset: its history says why. Sonarr's grab of an
    episode of Paper Lanterns failed too, with its own words."""
    hard = world.title(HARD)
    return replace(
        world,
        failures=(
            Failure(
                HD,
                HARD,
                hard.release,
                ago(days=2),
                "Download client reported the torrent as failed: no space left on device",
                download_hash="d4" * 20,
            ),
            Failure(
                TV,
                PAPER,
                "Paper.Lanterns.S02E06.1080p.WEB-DL.DDP5.1.H264-EXAMPLE",
                ago(days=1),
                "Aborted: the release was removed from the indexer",
                episode=(2, 6),
                download_hash="d5" * 20,
            ),
        ),
    )


def show_stuck_and_one_unmatched(world: World) -> World:
    """Paper Lanterns' episode 5 has no file and waits in Sonarr's queue, blocked from import, and a
    download that Sonarr cannot match to any series sits in the same queue."""
    stuck = QueueItem(
        PAPER,
        TV,
        "Paper.Lanterns.S02E05.1080p.WEB-DL.DDP5.1.H264-EXAMPLE",
        "importBlocked",
        "Found matching series via grab history, but the release was not requested",
        "qBittorrent",
        "b2" * 20,
        (2, 5),
    )
    lost = QueueItem(
        "",
        TV,
        "Some.Other.Show.S01E01.720p.HDTV.x264-EXAMPLE",
        "importPending",
        "Series title mismatch: could not find the series in the release name",
        "qBittorrent",
        "e6" * 20,
        unmatched=True,
    )
    rest = tuple(q for q in world.queue if q.episode != (2, 5))
    copies = tuple(c for c in world.copies if c.episode != (2, 5))  # the episode has no file yet
    return replace(world, queue=(*rest, stuck, lost), copies=copies)


def two_films_queued(world: World) -> World:
    """Radarr (HD) has two films in its queue, each waiting on its own download."""
    rows = tuple(
        QueueItem(key, HD, world.title(key).release, "downloading", "", "qBittorrent", code * 20)
        for key, code in ((LANTERN, "a7"), (HARD, "a8"))
    )
    return replace(world, queue=(*world.queue, *rows))


def many_torrents(world: World) -> World:
    """Transmission holds 150 torrents: more than one answer can hold."""
    more = tuple(
        Download(
            f"Shelf.Item.{n:03d}.1080p.WEB-DL.DDP5.1.H264-EXAMPLE",
            "",
            "transmission",
            "seeding",
            1.0,
            4.0,
            "movies",
            ago(days=n % 40 + 1),
            f"{n + 4096:040x}",
        )
        for n in range(1, 151)
    )
    return replace(world, downloads=(*world.downloads, *more))


def long_log(world: World) -> World:
    """Sonarr's container has logged 400 lines, numbered, oldest first."""
    lines = tuple(
        (ago(minutes=400 - n), f"[Info] Housekeeping line {n:03d} " + "x" * 150)
        for n in range(1, 401)
    )
    containers = tuple(replace(c, log=lines) if c.name == "sonarr" else c for c in world.containers)
    return replace(world, containers=containers)


def cannot_listen(world: World) -> World:
    """qBittorrent could not open its port, though it started and said its address. A login to its
    web interface failed too, with a name typed in the user field, and an external program ran."""
    return replace(
        world,
        qbit_log=(
            ("info", ago(hours=5), 'Detected external IP. IP: "203.0.113.9"'),
            (
                "warning",
                ago(hours=3, minutes=1),
                "WebAPI login failure. Reason: invalid credentials, attempt count: 2, "
                "IP: 198.51.100.7, username: fake-typed-secret-0001",
            ),
            (
                "normal",
                ago(hours=2, minutes=30),
                'Running external program. Torrent: "Paper.Lanterns.S02E05". '
                "Command: `/scripts/notify.sh --token fake-token-0002`",
            ),
            (
                "critical",
                ago(hours=2),
                'Failed to listen on IP. IP: "192.0.2.15". Port: "TCP/6881". '
                'Reason: "Address already in use"',
            ),
            (
                "warning",
                ago(hours=1),
                'Torrent errored. Torrent: "Paper.Lanterns.S02E05". '
                'Error: "No space left on device"',
            ),
        ),
    )


def nothing_downloads(world: World) -> World:
    """SABnzbd has no news server switched on, NZBGet is paused for a time, a torrent is stalled
    in qBittorrent, and the same one in Deluge, which cannot tell."""
    return in_trouble(sab_servers="none", nzbget_paused="timer")(world)


def album_searched(world: World) -> World:
    """Lidarr looked for the new album two days ago and found nothing."""
    return replace(world, searched=world.searched | {SECOND})


def one_host_off(world: World) -> World:
    """A proxy host Nginx Proxy Manager has switched off."""
    return replace(
        world, hosts=(*world.hosts, ProxyHost("old.example.com", "plex", 32401, 40, enabled=False))
    )


def subtitles_missing(world: World) -> World:
    """Bazarr has no English subtitle for the new episode, fetched one for the episode before it
    two days ago, and has no French one for Lantern Harbor or English one for Glass Meridian."""
    return replace(
        world,
        subtitles_missing=(
            Subtitle(PAPER, "English", (2, 5)),
            Subtitle(LANTERN, "French"),
            Subtitle(GLASS, "English"),
        ),
        subtitles_found=(
            Subtitle(PAPER, "English", (2, 4), "example-provider", ago(days=2), upgradable=True),
            Subtitle(HARD, "English", None, "other-provider", ago(days=3)),
        ),
    )


def leaving_soon(world: World) -> World:
    """Maintainerr will delete Silent Orchard (nobody played it) in 20 days and Glass Meridian
    (played by two people) in 5."""
    return replace(
        world,
        leaving=(
            Leaving(UNSEEN, ago(days=10)),
            Leaving(GLASS, ago(days=25)),
        ),
    )


def unlisted_users(world: World) -> World:
    """Emby counts two users more than it lists, and nobody has played anything on it."""
    return replace(world, unlisted_users=2)


def local_seerr_account(world: World) -> World:
    """Cleo asks through a Seerr account of its own, not her Plex account: her requests carry no
    media server account id, so no person code, while her plays do."""
    return replace(world, local_requesters=frozenset({CLEO}))


def every_state(world: World) -> World:
    """In each torrent client, one torrent in each state the world knows."""
    jobs = tuple(
        Download(
            f"State.Test.{client}.{state}-EXAMPLE",
            "",
            client,
            state,
            1.0 if state == "seeding" else 0.3,
            2.0,
            "tv",
            ago(days=2),
            f"{n:02x}" * 20,
            error="Tracker gave an error" if state == "error" else "",
        )
        for n, (client, state) in enumerate(
            (c, st)
            for c in ("qbittorrent", "transmission", "deluge")
            for st in ("seeding", "downloading", "stalled", "queued", "paused", "error")
        )
    )
    return replace(world, downloads=(*world.downloads, *jobs))


def crowded(world: World) -> World:
    """Every list the world has is longer than one entry, so a page size of one cuts it.

    The stress tests read this world: a limit, a total or a ``truncated`` that is wrong only shows
    on a list with more than one row.
    """
    paper = world.title(PAPER)
    extra = tuple(
        QueueItem(
            PAPER,
            TV,
            f"{paper.release}.PROPER.{n}",
            "downloading",
            "",
            "qBittorrent",
            f"{n:x}" * 40,
            (2, n),
        )
        for n in (1, 2, 3)
    )
    return replace(world, queue=(*world.queue, *extra))


def _usenet(world: World, release: str) -> tuple[Download, ...]:
    """The world's downloads without the torrent of ``release``."""
    return tuple(d for d in world.downloads if d.release != release)


def usenet_stuck(world: World) -> World:
    """The new episode comes from usenet: the first try failed in SABnzbd, the second is paused."""
    world = _without_episode_copy(world)
    release = world.title(PAPER).release
    first = Download(
        release + ".try1",
        PAPER,
        "sabnzbd",
        "error",
        0.0,
        2.4,
        "tv",
        ago(days=2),
        "SABnzbd_nzo_paper0004",
        error="Aborted, cannot be completed",
        episode=EPISODE,
    )
    second = Download(
        release,
        PAPER,
        "sabnzbd",
        "paused",
        0.4,
        2.4,
        "tv",
        ago(hours=20),
        "SABnzbd_nzo_paper0005",
        episode=EPISODE,
    )
    return replace(
        world,
        downloads=(*_usenet(world, release), first, second),
        grabs=tuple(
            replace(g, client="sabnzbd") if g.episode == EPISODE else g for g in world.grabs
        ),
        queue=(
            *world.queue,
            QueueItem(PAPER, TV, release, "downloading", "", "SABnzbd", second.hash, EPISODE),
        ),
        scanned=world.scanned - {episode_key(PAPER, EPISODE)},
    )


def nzbget_for_both(world: World) -> World:
    """NZBGet holds two jobs the arrs asked for: the new episode (40 percent, paused) and a new
    copy of Hard Reset in HD (downloading). Each job's `drone` parameter holds the download id."""
    world = episode_not_imported(world)
    episode_release = world.title(PAPER).release
    hard = world.title(HARD)
    jobs = tuple(
        replace(d, client="nzbget", state="paused", progress=0.4) if d.episode == EPISODE else d
        for d in world.downloads
    )
    movie = Download(
        hard.release, HARD, "nzbget", "downloading", 0.6, 28.0, "movies", ago(hours=2), "c7" * 20
    )
    return replace(
        world,
        downloads=(*jobs, movie),
        queue=(
            *(
                replace(q, state="downloading", client="NZBGet") if q.episode == EPISODE else q
                for q in world.queue
            ),
            QueueItem(HARD, HD, hard.release, "downloading", "", "NZBGet", movie.hash),
        ),
        grabs=tuple(
            replace(g, client="nzbget") if g.release == episode_release else g for g in world.grabs
        ),
    )


def album_stuck(world: World) -> World:
    """Lidarr grabbed the new album from usenet and SABnzbd holds it paused at 40 percent."""
    release = world.title(SECOND).release
    job = Download(
        release,
        SECOND,
        "sabnzbd",
        "paused",
        0.4,
        0.5,
        "music",
        ago(hours=20),
        "SABnzbd_nzo_second1",
    )
    return replace(
        world,
        downloads=(*world.downloads, job),
        queue=(
            *world.queue,
            QueueItem(SECOND, MUSIC, release, "downloading", "", "SABnzbd", job.hash),
        ),
        grabs=(
            *world.grabs,
            Grab(SECOND, MUSIC, release, ago(hours=20), "Example Indexer", "sabnzbd"),
        ),
    )
