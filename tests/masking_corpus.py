"""The realistic corpus for Uptime Kuma's move to the shared masker (#333, migration bar 1).

Each name is a monitor's name in one ``kuma_status`` call, during which MCParr holds :data:`HELD`,
of which :data:`USER_NAMES` are held only as user names, and Kuma's monitors have the URLs in
:data:`URLS`. The names are the Kuma test fixtures' names,
the inputs of ``safety/data/redact_unmarked_f2c9936.json`` and ``safety/test_redact_exact.py``,
and monitor names with addresses, URLs, held values and the URLs' own parts in them.

Uptime Kuma's corpus is first; qBittorrent's (step 2) follows it, with its own snapshot, below.

``python tests/masking_corpus.py --write`` writes each name and the name ``kuma_status`` returns
for it to :data:`SNAPSHOT`: run on a checkout of the commit it names, under two hash seeds that
must agree. ``python tests/masking_corpus.py`` prints, as JSON, what this checkout returns for
the snapshot's names; ``--permutations`` prints what the masker gives for every order of the
values in :data:`PERMUTED` (migration bar 3). All values are fake.

qBittorrent: ``--qbittorrent`` prints what ``qbittorrent_torrents`` and ``qbittorrent_categories``
return for the corpus of :func:`qbt_corpus`, and ``--qbittorrent --write`` writes it, with the
same call's names, to :data:`QBT_SNAPSHOT` (run on a checkout of :data:`QBT_COMMIT`).
"""

from __future__ import annotations

import inspect
import itertools
import json
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote

import anyio
from kind_harness import FAKE_KEY, call

from mcparr.kinds.kuma import KUMA, Monitors
from mcparr.kinds.qbittorrent import QBITTORRENT, Categories, Torrents
from mcparr.safety.redact import HeldSecrets, holding

HERE = Path(__file__).parent
SNAPSHOT = HERE / "safety" / "data" / "kuma_main_f228553.json"
COMMIT = "f228553"

KUMA_KEY = "uk1_fakeKumaKey0000"
# User names that are common words, held as an instance's user name only (#333).
USER_NAMES = ("admin", "plex", "dashboard")
HELD = (KUMA_KEY, FAKE_KEY, "fake-qbit-pass-0000", "mediafake", *USER_NAMES)
SECRET_URL = "https://watcher:fake-password-0000@203.0.113.5/health?token=fake-token-0000"
URLS = (
    SECRET_URL,
    "https://status.example.net",
    "https://probe7:fake%40pass-0002@198.51.100.20:8443/ping?apikey=fake-apikey-0003&x=1",
    "http://203.0.113.9:8096/health",
    # A user name that is a common word, which a monitor's name holds as one (#343).
    "http://admin:fake-admin-pass-0004@203.0.113.30/",
    # A user name of 3 characters or more and a domain name that a name may write, and one of two
    # characters, which is never declared (step 4g).
    "https://ci:fake-pw-0005@registry.example.com:5000/v2/",
    "https://ab:fake-pw-0006@203.0.113.40/",
)
# What each monitor's ``monitor_hostname`` label holds, in turn (step 4g): none, a domain name, one
# plain word (a service's own name: never declared), an address, a machine's name with a hyphen, a
# bare IPv6 address, another plain word, a name with a digit.
HOSTS = (
    "null",
    "nas.example.com",
    "plex",
    "198.51.100.20",
    "media-01.example.net",
    "2001:db8::53",
    "movies",
    "pve01",
)

_KUMA_FIXTURES = (
    "Web site",
    "Storage",
    "Updates",
    "Backups",
    'Say "hi" \\ there\nnext',
    "Same",
    "Cert only",
    "Weird",
    "Lettered id",
    "Superscript id",
    "Long id",
    "Timed",
    "web " * 100,
    "Check https://watcher:fake-password-0000@203.0.113.5/?apikey=fake-token-0000",
)
_MONITOR_NAMES = (
    "Plex",
    "Sonarr (198.51.100.20:8989)",
    "NAS ping 203.0.113.7",
    "Home Assistant https://ha.example.com",
    "Router admin page",
    "Router Admin page",
    "NAS admin console",
    "admin",
    "Admin",
    "Plex Media Server",
    "plex-server ping",
    "Downloads Dashboard",
    "Grafana dashboard",
    # The hosts of HOSTS and the URLs' hosts and user names, as a monitor's name writes them
    # (step 4g).
    "NAS nas.example.com",
    "NAS (nas)",
    "Nas.Example.Com:443 ping",
    "Plex (plex) ping",
    "plex",
    "Movies",
    "movies server",
    "media-01.example.net up",
    "Media-01 ping",
    "pve01 down",
    "PVE01",
    "Ping 2001:db8::53",
    "Registry registry.example.com:5000",
    "status.example.net",
    "Web status.example.net",
    "ci pipeline",
    "ab test",
    "Watcher heartbeat",
    "WATCHER",
    "probe7 and Probe7",
    "NAS ci",
    "DNS 2001:db8::53",
    "Jellyfin https://watcher:fake-password-0000@media.example.com/health",
    "qBittorrent http://203.0.113.9:8080/api/v2/app/version?token=fake-token-0000",
    "Mail to ops@example.org",
    f"Kuma itself (key {KUMA_KEY})",
    f"Sonarr api {FAKE_KEY}",
    "mediafake's NAS",
    "qBittorrent fake-qbit-pass-0000 login",
    "watcher heartbeat",
    "probe7 edge",
    "Backups fake-password-0000",
    "Push fake-token-0000",
    "Edge fake%40pass-0002 and fake@pass-0002",
    "Status fake-apikey-0003",
    "Sonarr " * 27 + "at 192.0.2.10 is down",
    "Radarr " * 27 + "at https://watcher:fake-password-0000@203.0.113.5/x",
    "Long " * 39 + "fake-password-0000 end",
)


def names() -> list[str]:
    """The corpus, each name once, in a fixed order."""
    data = json.loads((HERE / "safety" / "data" / "redact_unmarked_f2c9936.json").read_text())
    from safety import test_redact_exact

    [rows] = [
        m.args[1] for m in vars(test_redact_exact.test_the_replacement_is_exact)["pytestmark"]
    ]
    found = [*_KUMA_FIXTURES, *(t for t, _ in data["redact"]), *(t for t, _ in rows)]
    return list(dict.fromkeys(n for n in [*found, *_MONITOR_NAMES] if n))


def _label(value: str) -> str:
    return value.replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def held() -> HeldSecrets:
    """:data:`HELD`, :data:`USER_NAMES` watched (#300) and, where the redactor knows them (since
    #333), held as user names only."""
    if "user_names" in inspect.signature(HeldSecrets).parameters:
        return HeldSecrets(HELD, watch=USER_NAMES, user_names=USER_NAMES)
    return HeldSecrets(HELD, watch=USER_NAMES)


async def _returned(corpus: list[str]) -> list[str | None]:
    lines = [
        f'monitor_status{{monitor_id="{i}",monitor_name="{_label(name)}",monitor_type="http",'
        f'monitor_url="{_label(URLS[i % len(URLS)])}",'
        f'monitor_hostname="{_label(HOSTS[i % len(HOSTS)])}",monitor_port="null"}} 1'
        for i, name in enumerate(corpus)
    ]
    body = "\n".join(["# TYPE monitor_status gauge", *lines, ""]).encode()
    with holding(held()):
        output, _ = await call(KUMA, "kuma_status", {"/metrics": body}, {"limit": 500})
    assert isinstance(output, Monitors)
    by_id = {m.monitor_id: m.name for m in output.monitors}
    return [by_id[i] for i in range(len(corpus))]


def returned(corpus: list[str]) -> list[str | None]:
    """The name ``kuma_status`` returns for each of ``corpus``, all in one call."""
    result: list[str | None] = anyio.run(_returned, corpus)
    return result


# Values in a text that overlap, start alike, hold one another and are as long as one another (as
# in #311), with a held value among them.
PERMUTED = (
    ("fake-pass-0000", "credential"),
    ("fake-pass-0000-tail", "credential"),
    ("abcd1234", "userinfo"),
    ("cd1234ef", "credential"),
    ("ab", "userinfo"),
    ("REDACTED", "credential"),
)
PERMUTED_TEXTS = (
    "a fake-pass-0000-tail and abcd1234ef ab at 192.0.2.1 [REDACTED] x",
    "fake%2Dpass-0000 FAKE-PASS-0000-TAIL abcd1234ef0 ab-ab token=ab",
    "https://ab:cd1234ef@203.0.113.5/ fake-pass-\u200b0000 ab\u200bcd1234 " + "x" * 160,
)


def permutation_outputs() -> dict[str, list[str]]:
    """For each of :data:`PERMUTED_TEXTS`, the distinct outputs the masker gives over every
    order of :data:`PERMUTED`, during a call that holds ``mediafake`` and ``fake-pass-0000``."""
    from mcparr.kinds.common import text
    from mcparr.safety.masker import Category, Declared, Literal

    literals = [Literal(value, Category(category)) for value, category in PERMUTED]
    seen: dict[str, set[str]] = {t: set() for t in PERMUTED_TEXTS}
    with holding(HeldSecrets(("mediafake", "fake-pass-0000"))):
        for order in itertools.permutations(literals):
            declared = Declared(order)
            for t in PERMUTED_TEXTS:
                seen[t].add(str(text("kuma", "monitor.name", t, max_length=200, declared=declared)))
    return {t: sorted(outputs) for t, outputs in seen.items()}


# --- qBittorrent (#333, step 2) -------------------------------------------------------------------

QBT_SNAPSHOT = HERE / "safety" / "data" / "qbittorrent_main_5a2c2df.json"
QBT_COMMIT = "5a2c2df"
QBT_KEY = "qbt_fakeKey0" + "0" * 19 + "a"
QBT_HELD = (*HELD, QBT_KEY)
# Each torrent's ``tracker`` field, in turn: with a passkey in its path, with a passkey in a
# parameter, none, an address, a path that holds a release's own words (the passkey rule reads it
# as one), the Kuma URLs' userinfo and parameters, no tracker yet, one that is no host, a host in
# capitals, and one in another script.
QBT_TRACKERS = (
    "https://trackuser:fake-pass-9@tracker.example.org/announce",
    "https://tracker.example.org:443/9f8e7d6c5b4a39281706f5e4d3c2b1a0/announce",
    "https://tracker.example.net/announce?passkey=fake-passkey-0000&uid=12345",
    "udp://open.example.com:6969/announce",
    "http://203.0.113.9:6969/announce",
    "https://private.example.org/x264-1080p/announce",
    SECRET_URL,
    "",
    "http://[2001:db8::1]:6969/announce",
    "https://Tracker.EXAMPLE.org/announce",
    "https://t.example.net/a/Zk93fLq0Pw71xYtB/announce.php?id=8812&k=fake-pk-A1B2C3D4E5F6",
    "https://tracker.xn--e1afmkfd.example/announce",
    "https://tracker.example.org/announce?name=Show%20Name&numwant=50",
)
QBT_CATEGORIES = (
    "tv",
    "movies",
    "tv-sonarr",
    "radarr",
    "Music",
    "audiobooks",
    "books/fiction",
    "Anime",
    "4K Movies",
    "TV Shows (UHD)",
    "Linux ISOs",
    "[Archive]",
    "\u0424\u0438\u043b\u044c\u043c\u044b",
    "\u6620\u753b",
    "\u00c9v\u00e8nements",
    "cross-seed",
    "sonarr-4k",
    "mediafake-tv",
    "admin",
    "Plex",
    "uploads fake-token-0000",
    "x264-1080p",
    "9f8e7d6c5b4a39281706f5e4d3c2b1a0",
)
_RELEASES = (
    "Show.Name.S01E02.1080p.WEB-DL.DDP5.1.H.264-GRP",
    "Show Name (2019) Season 3 S03 (1080p BluRay x265 HEVC 10bit AAC 5.1 Silence)",
    "Movie.Title.2021.2160p.UHD.BluRay.REMUX.HDR10.HEVC.Atmos-GROUP",
    "Movie.Title.2021.1080p.BluRay.x264-GRP",
    "Movie Title (2021) [1080p] [BluRay] [5.1] [YTS.MX]",
    "Film.Titre.2018.FRENCH.1080p.WEB.H264-GRP",
    "Film.Titel.2017.GERMAN.DL.1080p.BluRay.x264-GRP",
    "Pel\u00edcula.T\u00edtulo.2016.SPANISH.720p.HDTV.x264-GRP",
    "\u0424\u0438\u043b\u044c\u043c.2015.BDRip.1080p",
    "\u6620\u753b\u30bf\u30a4\u30c8\u30eb (2020) [1080p]",
    "[SubsPlease] Anime Title - 07 (1080p) [8C2A12F0].mkv",
    "[Erai-raws] Anime Title - 12 [1080p][Multiple Subtitle][A1B2C3D4]",
    "[Group] Anime Title (BD 1920x1080 x264 FLAC)",
    "Linux.ISO.2024.04.amd64.iso",
    "ubuntu-24.04.1-desktop-amd64.iso",
    "Artist - Album Name (2020) [FLAC 24bit-96kHz]",
    "Artist - Album Name (2020) [MP3 320]",
    "Author Name - Book Title (2018) [EPUB]",
    "Author Name - Book Title (2018) (Narrated by Reader Name) [M4B 64kbps]",
    "Show.Name.S01.COMPLETE.720p.HDTV.x264-GRP",
    "Show.Name.S10E100.PROPER.REPACK.1080p.AMZN.WEB-DL.DDP5.1.H.264-GRP",
    "Show.Name.2024.S02E03.Episode.Title.2160p.NF.WEB-DL.DV.HDR.H.265-GRP",
    "Documentary.Name.2010.1080p.BluRay.DTS.x264-GRP",
    "Movie.Title.1999.REMASTERED.1080p.BluRay.x264-GRP",
    "Movie.Title.1984.Criterion.Collection.1080p.BluRay.FLAC.1.0.x264",
    "Movie.Title.2022.IMAX.2160p.WEB-DL.DDP5.1.Atmos.HDR.HEVC-GRP",
    "Movie.Title.2022.MULTi.1080p.BluRay.x264-GRP",
    "Movie Title 2022 1080p WEBRip 5.1 x264 - GRP [8c212779b4abde7c6bc608063a0d008b7e40ce32]",
    "Movie.Title.2022.1080p.[8c212779b4abde7c6bc608063a0d008b7e40ce32].mkv",
    "8c212779b4abde7c6bc608063a0d008b7e40ce32",
    "[a1b2c3d4e5f6a7b8] Release Name",
    "Show.Name.S01E01.720p.HDTV.x264-GRP.nfo",
    "Show.Name.S01E01.Episode.Title.1080p.HULU.WEB-DL.DDP5.1.H.264-GRP.mkv",
    "Show Name - S02E05 - Episode Title [WEBDL-1080p][EAC3 5.1][h264]-GRP",
    "Show Name - 2x05 - Episode Title",
    "show_name_s02e05_720p_web_h264",
    "Movie_Title_(2005)_x264_720p_BRRip",
    "Movie.Title.2005.DVDRip.XviD-GRP",
    "Movie.Title.2005.DVDR.NTSC",
    "Movie.Title.2005.3D.HSBS.1080p.BluRay.x264-GRP",
    "Series.Title.S04E01.VOSTFR.1080p.WEB.x264-GRP",
    "Serie.Titel.S04E01.GERMAN.DL.720p.WEB.h264-GRP",
    "S\u00e9rie.Titre.S01E01.FRENCH.720p.HDTV.x264",
    "Show.Name.US.S01E01.1080p.WEB.h264-GRP",
    "Show.Name.2019.S01E01.1080p.WEB.h264-GRP",
    "Game.Name.v1.2.3.Update.Only-GRP",
    "Game Name [FitGirl Repack]",
    "Software.Name.2024.v12.0.Multilingual.x64",
    "Podcast.Name.2024-03-01.Episode.200.mp3",
    "Sports.League.2024.03.01.Team.vs.Team.1080p.WEB.h264-GRP",
    "Concert.Name.2019.1080p.BluRay.x264.DTS-GRP",
    "Course.Name.Complete.Video.Training.2023",
    "Comic Name #045 (2021) (Digital) (Group)",
    "Magazine Name - March 2024 (PDF)",
    "Movie.Title.2022.1080p.BluRay.x264-GRP.mkv with a very long name " + "word " * 20,
    "Show.Name." + "S01E01." * 60 + "1080p-GRP",
    "A",
    "x",
    "  Movie Title   2022  ",
    "Movie\tTitle\n2022",
    "Movie.Title.2022.ip.192.0.2.55.1080p",
    "Movie.Title.2022.contact.ops@example.org",
    "Movie.Title.2022.from.https://example.org/some/page.1080p",
    "Movie.Title.2022.[REDACTED].1080p",
    "Release shared by user admin",
    "Release shared by Admin",
    "Uploaded by trackuser",
    "TrackUser uploads",
    "plex.Media.Server.Setup.2024.exe",
    "Mediafake.Presents.Movie.Title.2022",
    "Show.Name.S01E01.1080p.fake-passkey-0000.mkv",
    "Show.Name.S01E01.1080p.9f8e7d6c5b4a39281706f5e4d3c2b1a0.mkv",
    "Show.Name.S01E01.Zk93fLq0Pw71xYtB.mkv",
    "Movie.Title.2022.x264-1080p.mkv",
    "Movie.Title.2022.fake-pk-A1B2C3D4E5F6.mkv",
    f"Movie.Title.2022.{QBT_KEY}.mkv",
    f"Movie.Title.2022.{FAKE_KEY}.mkv",
    "Movie.Title.2022.fake-qbit-pass-0000.mkv",
    "Movie.Title.2022.fake%2Dpasskey%2D0000.mkv",
    "Movie.Title.2022.FAKE-PASSKEY-0000.mkv",
    "Movie.Title.2022.fake-pass\u200bkey-0000.mkv",
    "Movie.Title.2022.1080p.announce.mkv",
    "Movie.Title.2022.scrape.tracker.php.mkv",
    "Movie.Title.2022.12345678.mkv",
    "Movie.Title.2022.abcd1234.mkv",
    "Movie.Title.2022.a1b2c3d.mkv",
)


def qbt_corpus() -> list[str]:
    """The names of a qBittorrent call: Kuma's names (text the redactor sees in any free text),
    then realistic release names, each once, in a fixed order."""
    return list(dict.fromkeys([*names(), *_RELEASES]))


def qbt_held() -> HeldSecrets:
    """:data:`QBT_HELD`, with :data:`USER_NAMES` watched and held as user names only."""
    if "user_names" in inspect.signature(HeldSecrets).parameters:
        return HeldSecrets(QBT_HELD, watch=USER_NAMES, user_names=USER_NAMES)
    return HeldSecrets(QBT_HELD, watch=USER_NAMES)


def _magnet(name: str, trackers: tuple[str, ...]) -> str:
    return f"magnet:?xt=urn:btih:8c21&dn={quote(name)}" + "".join(
        f"&tr={quote(t, safe='')}" for t in trackers
    )


def qbt_torrents(corpus: list[str]) -> list[dict[str, Any]]:
    """One torrent for each name, with the categories and trackers in turn, and in its magnet link
    the tracker after its own."""
    found: list[dict[str, Any]] = []
    for i, name in enumerate(corpus):
        tracker = QBT_TRACKERS[i % len(QBT_TRACKERS)]
        second = QBT_TRACKERS[(i + 1) % len(QBT_TRACKERS)]
        found.append(
            {
                "name": name,
                "category": QBT_CATEGORIES[i % len(QBT_CATEGORIES)],
                "tracker": tracker,
                "magnet_uri": _magnet(name, (tracker, second)),
                "hash": f"{i:040x}",
                "state": "stalledUP",
                "added_on": 1765000000 - i,
            }
        )
    return found


async def _qbt_returned(corpus: list[str], held_values: bool) -> dict[str, Any]:
    listed = qbt_torrents(corpus)
    answers = {
        "/api/v2/torrents/info": listed,
        "/api/v2/torrents/count": str(len(listed)).encode(),
        "/api/v2/torrents/categories": {c: {"name": c, "savePath": "/x"} for c in QBT_CATEGORIES},
    }
    with holding(qbt_held() if held_values else HeldSecrets(())):
        found, _ = await call(QBITTORRENT, "qbittorrent_torrents", answers, {"limit": 500})
        listing, _ = await call(QBITTORRENT, "qbittorrent_categories", answers)
    assert isinstance(found, Torrents)
    assert isinstance(listing, Categories)
    assert len(found.items) == len(listed)
    return {
        "names": [t.name for t in found.items],
        "categories": [t.category for t in found.items],
        "trackers": [t.tracker for t in found.items],
        "category_list": listing.categories,
    }


def qbt_returned(corpus: list[str]) -> dict[str, Any]:
    """What the two tools return for the corpus, one call each, with the held values and without."""
    return {
        "held": anyio.run(_qbt_returned, corpus, True),
        "plain": anyio.run(_qbt_returned, corpus, False),
    }


def qbt_main(arguments: list[str]) -> None:
    if "--write" in arguments:
        corpus = qbt_corpus()
        snapshot: dict[str, Any] = {
            "commit": QBT_COMMIT,
            "held": list(QBT_HELD),
            "trackers": list(QBT_TRACKERS),
            "categories": list(QBT_CATEGORIES),
            "names": corpus,
            "returned": qbt_returned(corpus),
        }
        QBT_SNAPSHOT.write_text(json.dumps(snapshot, indent=1, ensure_ascii=False) + "\n")
        return
    corpus = json.loads(QBT_SNAPSHOT.read_text())["names"]
    sys.stdout.write(json.dumps(qbt_returned(corpus)))


def main(arguments: list[str]) -> None:
    if "--qbittorrent" in arguments:
        qbt_main(arguments)
        return
    if "--write" in arguments:
        corpus = names()
        rows = [[n, r] for n, r in zip(corpus, returned(corpus), strict=True)]
        snapshot: dict[str, Any] = {
            "commit": COMMIT,
            "held": list(HELD),
            "urls": list(URLS),
            "rows": rows,
        }
        SNAPSHOT.write_text(json.dumps(snapshot, indent=1, ensure_ascii=False) + "\n")
        return
    if "--permutations" in arguments:
        sys.stdout.write(json.dumps(permutation_outputs()))
        return
    corpus = [name for name, _ in json.loads(SNAPSHOT.read_text())["rows"]]
    sys.stdout.write(json.dumps(returned(corpus)))


if __name__ == "__main__":
    main(sys.argv[1:])
