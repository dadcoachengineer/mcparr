"""The realistic corpus for the arr family's move to the shared masker (#333, step 3, PR 4).

Sonarr, Radarr, Prowlarr, Bazarr and Recyclarr return free text only through ``text()`` and
``message()``: each row of :func:`rows` is one such call (the service, the field name its tool
gives, the length it cuts to, and the text). The texts are the services' documented messages
(a queue item's status messages, a health check, a subtitle event, a Recyclarr log record) and
the release, series, indexer and client names they carry, with addresses, paths, logins, header
lines (with and without a space after the colon), line breaks, and the held values in the forms
bar 2 names. All values are fake, from the documentation address ranges.

Each row is run under the four :data:`SCENARIOS`: nothing held, long keys, also two short
passwords that are words, and also three user names held as user names only.

``python tests/masking_arr.py`` prints, as JSON, what this checkout returns for every row under
every scenario. ``--off`` first turns the switch off for the group, which is main's path.
``--write`` writes the rows and what the checkout returns to :data:`SNAPSHOT`: run it on a
checkout of :data:`COMMIT`, under two hash seeds that must agree. ``--changes`` writes to
:data:`CHANGES` each row where this checkout differs from the snapshot, with its kinds (see
:func:`kinds_of`).
"""

from __future__ import annotations

import html
import inspect
import json
import re
import sys
from pathlib import Path

from mcparr.kinds import common
from mcparr.kinds.common import text
from mcparr.safety.redact import HeldSecrets, holding

HERE = Path(__file__).parent
SNAPSHOT = HERE / "safety" / "data" / "arr_main_2871863.json"
CHANGES = HERE / "safety" / "data" / "arr_changes.json"
COMMIT = "2871863"
KINDS = ("sonarr", "radarr", "prowlarr", "bazarr", "recyclarr")

KEYS = (
    "fake-api-key-0000",
    "fake-radarr-key-00000000",
    "ab12cd34ef56ab12cd34ef56ab12cd34",
    "fake-token-0000",
    "fake-password-0000",
)
SHORT = ("plex", "movies")
USER_NAMES = ("admin", "plex", "dashboard")
SCENARIOS = ("none", "keys", "short", "users")


def held(scenario: str) -> HeldSecrets:
    """The values a call holds under ``scenario``."""
    if scenario == "none":
        return HeldSecrets(())
    if scenario == "keys":
        return HeldSecrets(KEYS)
    if scenario == "short":
        return HeldSecrets((*KEYS, *SHORT))
    if "user_names" in inspect.signature(HeldSecrets).parameters:
        return HeldSecrets((*KEYS, *USER_NAMES), watch=USER_NAMES, user_names=USER_NAMES)
    return HeldSecrets((*KEYS, *USER_NAMES), watch=USER_NAMES)


# --- what any of the five can carry in a message, a name or a title -----------------------------

_KEY = KEYS[0]
SHARED = (
    # Addresses, URLs and logins in errors.
    "Unable to communicate with qBittorrent. Http request timed out at "
    "http://192.0.2.10:8080/api/v2/app/webapiVersion",
    "Connection refused (192.0.2.10:8080)",
    "Name or service not known (downloads.example.net:8080)",
    "Error connecting to 2001:db8::5 port 8080: no route to host",
    "Login failed for user admin from 198.51.100.7",
    "Login failed for user jdoe",
    "Requested by Jane Doe (jdoe@example.org)",
    "Sent a report to ops@example.org",
    "GET http://192.0.2.10:8989/api/v3/queue?apikey=fake-api-key-0000 failed",
    "Request to https://watcher:fake-password-0000@203.0.113.5:8443/x failed",
    "401 Unauthorized: invalid API key fake-api-key-0000",
    "Redirected to https://sonarr.example.net/login?ReturnUrl=%2Fapi%2Fv3",
    # Header lines, with and without a space after the colon.
    "Request headers: X-Api-Key: fake-api-key-0000, Accept: */*",
    "Request headers: X-Api-Key:fake-api-key-0000, Accept: */*",
    "Authorization: Bearer fake-token-0000",
    "Authorization:Bearer fake-token-0000",
    "Cookie: SID=fake-session-0000; theme=dark",
    "Cookie:SID=fake-session-0000; theme=dark",
    "Plex Media Server on nas.example.net: X-Plex-Token:abc123def456",
    "Plex Media Server on nas.example.net: X-Plex-Token: abc123def456",
    "Set-Cookie:sessionid=fake-session-0000; Path=/; HttpOnly",
    "X-Forwarded-For:203.0.113.44 X-Real-IP:203.0.113.45",
    "base_url: http://192.0.2.10:8989 api_key: fake-api-key-0000",
    # Paths a download or an import names.
    "No files found are eligible for import in /downloads/complete/Show.Name.S01E02.1080p-GRP",
    "Import failed, path does not exist or is not accessible: /downloads/tv/Show.Name.S01E02.mkv",
    "Missing root folder: /data/media/tv",
    "Unable to parse /data/media/movies/Movie Title (2021)/Movie Title (2021).mkv",
    "Cannot write to \\\\nas\\media\\Movies\\Movie Title (2021)",
    "C:\\Downloads\\Show.Name.S01E02.1080p.WEB-DL-GRP\\Show.Name.S01E02.mkv not found",
    "Permission denied on /downloads/tv/Show.Name by user admin",
    # Line breaks.
    "Import failed\nPath: /downloads/tv/Show.Name\nlogin admin password fake-password-0000",
    "First line\r\nX-Api-Key:fake-api-key-0000\r\nlast line",
    "Tab\tseparated\tfake-token-0000\tvalue",
    # The held values, bare and in the forms bar 2 names.
    f"The key is {_KEY}",
    f"The key is {_KEY.upper()}",
    "The key is fake%2Dapi%2Dkey%2D0000",
    "The key is fake\\u002dapi-key-0000",
    "The key is fake&#45;api-key-0000",
    "The key is fake&#x2d;api-key-0000",
    "The key is &#102;ake-api-key-0000",
    "The key is f&#0097;ke-api-key-0000",
    "The key is fake&hyphen;api-key-0000",
    "The key is fake-api\u200b-key-0000",
    "The key is fake-api\u00ad-key-0000",
    "A key ab12cd34ef56ab12cd34ef56ab12cd34 and AB12CD34EF56AB12CD34EF56AB12CD34",
    "A key ab12cd34ef56ab12cd34ef56ab12cd34 in the path /api/v3/ab12cd34ef56ab12cd34ef56ab12cd34/x",
    "A password fake-password-0000, a token fake-token-0000.",
    "fake-token-0000fake-password-0000",
    "Ends with the key" + _KEY,
    # Short passwords and user names that are words.
    "Plex Media Server is not reachable",
    "plex",
    "Movies",
    "Movies library",
    "/movies/Movie Title (2021)",
    "Download client plex-dl failed",
    "movies-hd and tv-hd",
    "The mediaplex service and the moviesite",
    "admin",
    "Admin console, dashboard and plex",
    "Release shared by user admin",
    "ADMIN PLEX",
    # A long text, with an address near the cut.
    "Unable to connect to the download client, " * 12 + "at 192.0.2.77:8080 after retries",
    "x" * 280 + " 192.0.2.78 trailing",
    "x" * 480 + " http://192.0.2.79:8080/x trailing",
)

# --- release names: a group's name or a site's tag in them, as the indexers write them ----------

RELEASES = (
    "Show.Name.S01E02.1080p.WEB-DL.DDP5.1.H.264-GRP",
    "Show.Name.S01E02.Episode.Title.1080p.AMZN.WEB-DL.DDP5.1.H.264-FAKEGRP",
    "Show.Name.2024.S02E03.2160p.WEB-DL.DV.HDR.H.265-GRP",
    "Show.Name.S03.COMPLETE.720p.HDTV.x264-GRP",
    "Show Name (2019) Season 3 S03 (1080p BluRay x265 HEVC 10bit AAC 5.1 Silence)",
    "Show Name - S02E05 - Episode Title [WEBDL-1080p][EAC3 5.1][h264]-GRP",
    "[ExampleSite] Show Name - 07 (1080p) [8C2A12F0].mkv",
    "[Example-Subs] Anime Title - 12 [1080p][Multiple Subtitle][A1B2C3D4]",
    "www.example-site.org - Show.Name.S01E02.720p.HDTV.x264",
    "Show.Name.S01E02.720p.HDTV.x264-GRP[example.site]",
    "Show.Name.S01E02.720p.HDTV.x264-GRP [site-tag]",
    "Movie.Title.2021.2160p.UHD.BluRay.REMUX.HDR10.HEVC.Atmos-GROUP",
    "Movie.Title.2021.1080p.BluRay.x264-GRP",
    "Movie Title (2021) [1080p] [BluRay] [5.1] [ExampleSite]",
    "Movie.Title.2021.MULTi.1080p.BluRay.x264-GRP",
    "Film.Titre.2018.FRENCH.1080p.WEB.H264-GRP",
    "Movie.Title.2022.1080p.WEBRip.5.1.x264-GRP [8c212779b4abde7c6bc608063a0d008b7e40ce32]",
    "Movie.Title.2021.1080p.BluRay.x264-PLEX",
    "Movie.Title.2021.1080p.BluRay.x264-MOVIES",
    "Movies.Title.2021.1080p.WEB-DL-plex",
    "Plex.Release.Group.Presents.Movie.Title.2021.720p",
    "Movie.Title.2021.1080p.BluRay.x264-admin",
    "Movie.Title.2021.1080p.dashboard.x264",
    "Movie.Title.2021.contact.ops@example.org.1080p",
    "Movie.Title.2021.ip.192.0.2.55.1080p",
    "Movie.Title.2021.from.https://example.org/some/page.1080p",
    "Movie.Title.2021.fake-api-key-0000.1080p",
    "Movie.Title.2021.FAKE-API-KEY-0000.1080p",
    "Movie.Title.2021.fake%2Dapi%2Dkey%2D0000.1080p",
    "Movie.Title.2021.fake&#45;api-key-0000.1080p",
    "Movie.Title.2021.[REDACTED].1080p",
    "Show.Name." + "S01E01." * 50 + "1080p-GRP",
    "Pel\u00edcula.T\u00edtulo.2016.SPANISH.720p.HDTV.x264-GRP",
    "\u0424\u0438\u043b\u044c\u043c.2015.BDRip.1080p",
    "\u6620\u753b\u30bf\u30a4\u30c8\u30eb (2020) [1080p]",
)
TITLES = (
    "Show Name",
    "Show Name (2019)",
    "Show Name: The Return",
    "Episode Title",
    "Pilot",
    "Movie Title",
    "Movie Title (2021)",
    "Movies",
    "Plex",
    "The Admin",
    "Dashboard",
    "S\u00e9rie Titre",
    "\u6620\u753b\u30bf\u30a4\u30c8\u30eb",
    "Title with ops@example.org in it",
    "Title at 192.0.2.5",
    "Title fake-api-key-0000",
    "Title " + "word " * 70,
)
CLIENTS = (
    "qBittorrent",
    "qBittorrent (movies)",
    "SABnzbd",
    "Transmission",
    "Download Client 1",
    "plex",
    "Movies",
    "qBittorrent on 192.0.2.10",
    "downloads.example.net",
    "qbit fake-password-0000",
)
INDEXERS = (
    "Example Tracker",
    "Example Tracker (Prowlarr)",
    "Example Usenet (Prowlarr)",
    "ExampleTracker (API)",
    "Example Tracker (192.0.2.30)",
    "example-tracker.org",
    "Plex Indexer",
    "Movies Indexer",
    "Indexer fake-token-0000",
)
HEALTH = (
    "Indexers are unavailable due to failures: Example Tracker, Example Usenet",
    "No indexers available with RSS sync enabled, grabs will not be made automatically",
    "Unable to communicate with download client",
    "No download client is available",
    "Download client qBittorrent places downloads in the root folder /data/media/tv. You should "
    "not download to a root folder.",
    "Remote path mapping: Download client qBittorrent reports files in /downloads/tv but this "
    "directory does not appear to exist.",
    "New update is available",
    "Enable Completed Download Handling if possible",
    "Unable to communicate with qBittorrent. Http request timed out (192.0.2.10:8080)",
    "Download clients are unavailable due to failures",
)
QUEUE_MESSAGES = (
    "No files found are eligible for import in /downloads/complete/Show.Name.S01E02.1080p-GRP",
    "Episode file already imported at 2026-12-01 10:15:00",
    "Found matching series via grab history, but release was matched to series by ID. "
    "Automatic import is not possible",
    "Series title mismatch, automatic import is not possible",
    "Unable to determine if file is a sample",
    "One or more episodes expected in this release were not imported or missing from the release",
    "Import failed, path does not exist or is not accessible: "
    "/downloads/complete/Show.Name.S01E02.1080p-GRP/Show.Name.S01E02.mkv",
    "Movie.Title.2021.1080p.BluRay.x264-GRP: No files found are eligible for import",
    "Release is not an upgrade; existing file is Bluray-1080p (/data/media/movies/Movie Title)",
)
QUEUE_ERRORS = (
    "The download is stalled with no connections",
    "Failed: Unpack failed, not enough space on drive /downloads",
    "Unexpected error: Permission denied on /downloads/tv/Show.Name by user admin",
    "qBittorrent is reporting an error",
    "Downloading the torrent from http://192.0.2.31:9117/dl/x?apikey=fake-api-key-0000 failed",
)
NETWORKS = ("Example Network", "Example One", "Streaming Co", "Plex Channel", "Movies Now", "")
QUERIES = (
    "Show Name S01E01",
    "Show Name",
    "tt0123456",
    "imdbid:tt0123456",
    "tvdbid:12345 season 1",
    "Movie Title 2021 1080p",
    "{ImdbId:tt0123456}",
    "plex",
    "movies",
    "Show Name fake-api-key-0000",
)
SOURCES = (
    "Sonarr",
    "Radarr",
    "Sonarr-4k",
    "Prowlarr",
    "Unknown",
    "Search app (203.0.113.9)",
    "http://192.0.2.10:8989/api?apikey=fake-api-key-0000",
)
BAZARR_OBJECTS = (
    "/tv",
    "/movies",
    "/mnt/media/Movies",
    "Languages profile 'English'",
    "Sonarr at http://192.0.2.10:8989",
    "Radarr at http://192.0.2.11:7878/?apikey=fake-radarr-key-00000000",
    "/data/media/admin",
)
BAZARR_ISSUES = (
    "Path does not exist.",
    "Path is not writable.",
    "Permission denied for user admin on /mnt/media/tv",
    "Cannot connect to Sonarr at 192.0.2.10:8989",
    "Subtitles provider examplesubs is throttled until 2026-12-22 18:00",
    "Provider login failed for jdoe (password fake-password-0000)",
)
BAZARR_DESCRIPTIONS = (
    "English subtitles downloaded from examplesubs with a score of 91.3%.",
    "Spanish subtitles upgraded from examplesubs with a score of 88.0%.",
    "English subtitles manually uploaded by jdoe.",
    "English subtitles manually uploaded by admin.",
    "English subtitles synced with the video.",
    "English subtitle file Show.Name.S01E02.1080p.WEB-DL-GRP.en.srt deleted.",
    "Subtitles for /data/media/tv/Show Name/Season 01/Show.Name.S01E02.mkv saved.",
    "French subtitles downloaded from examplesubs (login fake-user, ip 192.0.2.40).",
    "English subtitles translated for plex and movies.",
)
RECYCLARR_NAMES = (
    "main",
    "sonarr",
    "radarr-4k",
    "tv",
    "movies",
    "plex",
    "Home Sonarr",
    "sonarr-192.0.2.10",
    "home sonarr (203.0.113.5)",
    "admin",
    "sonarr fake-api-key-0000",
)
RECYCLARR_PROBLEMS = (
    "Error: The Recyclarr server rejected the request: missing or wrong API key. Set "
    "server.api_key in /config/cli-settings.yml",
    "Unable to reach the Recyclarr server: Connection refused (192.0.2.12:8000)",
    "4k: Request to http://192.0.2.10:8989/api/v3/customformat failed with status 401 "
    "(Unauthorized)",
    "Unable to connect to 192.0.2.10:8989: Connection refused",
    "Response status code does not indicate success: 401 (Unauthorized).",
    "Failed to send notification: Response status code 500 from "
    "https://hooks.example.com/services/T000/B000/fake-token-0000",
    "Request headers: X-Api-Key: fake-api-key-0000, Accept: application/json",
    "Request headers: X-Api-Key:fake-api-key-0000, Accept: application/json",
    "Authorization:Bearer fake-token-0000",
    "YAML error at /config/recyclarr.yml line 12: sonarr 'main' base_url must be a valid URL",
    "Instance 'main' at http://sonarr.example.net:8989/ returned 502 Bad Gateway",
    "Skipping QualityProfile: dependency CustomFormat failed",
    "Custom format 'x265 (HD)' not found in the guide for plex",
    "Sync job 0f8e6c2a-1b3d-4e5f-8a9b-0c1d2e3f4a5b exceeded the 60-minute limit "
    "(server.sync_timeout) and was canceled (0123456789abcdef0123456789abcdef)",
    "Exiting due to fatal error",
    "Reason: path /config/repos/trash-guides/metadata.json not found",
)


def rows() -> list[list[object]]:
    """Each call the corpus makes: ``[service, field, max_length, text]``, each once, in a fixed
    order."""
    spec: list[tuple[str, str, int, tuple[str, ...]]] = []

    def arr(kind: str, movie: bool) -> None:
        title = "movie.title" if movie else "series.title"
        spec.extend(
            [
                (kind, title, 300, TITLES),
                (kind, "queue.title", 300, RELEASES),
                (kind, "history.source_title", 300, RELEASES),
                (kind, "queue.download_client", 300, CLIENTS),
                (kind, "queue.indexer", 300, INDEXERS),
                (kind, "queue.error", 500, QUEUE_ERRORS),
                (kind, "queue.message", 500, QUEUE_MESSAGES),
                (kind, "health.message", 500, HEALTH),
            ]
        )
        if movie:
            spec.append((kind, "movie.studio", 300, NETWORKS))
        else:
            spec.extend(
                [
                    (kind, "episode.title", 300, TITLES),
                    (kind, "series.network", 300, NETWORKS),
                ]
            )

    arr("sonarr", False)
    arr("radarr", True)
    spec.extend(
        [
            ("prowlarr", "indexer.name", 300, INDEXERS),
            ("prowlarr", "history.source", 300, SOURCES),
            ("prowlarr", "history.query", 300, QUERIES),
            ("prowlarr", "history.grab_title", 300, RELEASES),
            ("prowlarr", "health.message", 500, HEALTH),
            ("bazarr", "movie.title", 300, TITLES),
            ("bazarr", "series.title", 300, TITLES),
            ("bazarr", "episode.title", 300, TITLES),
            ("bazarr", "health.object", 500, BAZARR_OBJECTS),
            ("bazarr", "health.issue", 500, BAZARR_ISSUES),
            ("bazarr", "history.description", 500, BAZARR_DESCRIPTIONS),
            ("recyclarr", "instance.name", 100, RECYCLARR_NAMES),
            ("recyclarr", "problem.message", 300, RECYCLARR_PROBLEMS),
        ]
    )
    # The shared texts go through the field of each service that takes free text of any kind.
    for kind, field, length in (
        ("sonarr", "queue.message", 500),
        ("sonarr", "queue.error", 500),
        ("sonarr", "queue.title", 300),
        ("radarr", "queue.message", 500),
        ("radarr", "history.source_title", 300),
        ("prowlarr", "health.message", 500),
        ("prowlarr", "history.query", 300),
        ("bazarr", "history.description", 500),
        ("bazarr", "health.issue", 500),
        ("recyclarr", "problem.message", 300),
        ("recyclarr", "instance.name", 100),
    ):
        spec.append((kind, field, length, SHARED))
    seen: set[tuple[str, str, int, str]] = set()
    found: list[list[object]] = []
    for kind, field, length, texts in spec:
        for value in texts:
            key = (kind, field, length, value)
            if value and key not in seen:
                seen.add(key)
                found.append([kind, field, length, value])
    return found


def returned(corpus: list[list[object]], scenario: str) -> list[str | None]:
    """What ``text()`` gives for each row, in one call that holds what ``scenario`` holds."""
    out: list[str | None] = []
    with holding(held(scenario)):
        for kind, field, length, value in corpus:
            assert isinstance(kind, str)
            assert isinstance(field, str)
            assert isinstance(length, int)
            assert isinstance(value, str)
            out.append(text(kind, field, value, max_length=length))
    return out


def everything(corpus: list[list[object]]) -> dict[str, list[str | None]]:
    return {s: returned(corpus, s) for s in SCENARIOS}


# --- how a difference from main is told, and what kind it is ------------------------------------

_FENCE = re.compile(r"\A<<untrusted:[a-z0-9_.]*>>(.*)<</>>\Z", re.DOTALL)
_MARKER = re.compile(r"\[REDACTED(?:-[A-Z]+)?\]")
_SPLIT_MARKER = re.compile(r"\[REDACTED[A-Z-]*…")


def inner(fenced: str | None) -> str:
    """The text inside a fence; "" for None."""
    if fenced is None:
        return ""
    found = _FENCE.match(fenced)
    assert found is not None, fenced
    return found.group(1)


def shown(fenced: str | None) -> str:
    """What a result shows of a text: the text without its markers."""
    return _MARKER.sub("", inner(fenced))


def _plain(value: str) -> str:
    """``value`` with each HTML reference, percent-encoding and JSON escape read, in lower case."""
    for _ in range(3):
        value = html.unescape(value)
    value = re.sub(r"%([0-9a-fA-F]{2})", lambda m: chr(int(m.group(1), 16)), value)
    value = re.sub(r"\\u([0-9a-fA-F]{4})", lambda m: chr(int(m.group(1), 16)), value)
    return value.lower()


def hides_more(main: str | None, now: str | None) -> bool:
    """Whether what ``now`` shows is part of what ``main`` shows, in order: nothing is shown that
    main hid."""
    rest = iter(shown(main))
    return all(char in rest for char in shown(now))


def kinds_of(scenario: str, main: str | None, now: str | None) -> list[str]:
    """The kinds of difference between main's output and this one's for a text, under
    ``scenario``. Each kind is a property of the two outputs alone:

    - ``encoded``: a held key that main shows written in an encoding it misses (a percent
      escape, a JSON escape, an HTML reference) and this output hides;
    - ``short``: one of the two short passwords that main shows (inside a longer word, or in
      another case than the one held) and this output hides;
    - ``header space``: main wrote a space after a header's colon, as ``X: [REDACTED]``, and this
      output lets it go, as ``X:[REDACTED]``;
    - ``cut``: main's cut to length splits a marker and this output's does not. The working
      definition's bar allows it ("a cut never splits a marker"), and it hides more.
    """
    before, after = inner(main), inner(now)
    found = []
    keys = () if scenario == "none" else KEYS
    if any(
        k.lower() not in before.lower() and k.lower() in _plain(before) for k in keys
    ) and not any(k.lower() in _plain(after) for k in keys):
        found.append("encoded")
    if scenario == "short" and any(s in before.lower() and s not in after.lower() for s in SHORT):
        found.append("short")
    if re.search(r"[A-Za-z]: \[REDACTED", before) and re.search(r"[A-Za-z]:\[REDACTED", after):
        found.append("header space")
    if _SPLIT_MARKER.search(before) and not _SPLIT_MARKER.search(after):
        found.append("cut")
    return found


def problem(scenario: str, main: str | None, now: str | None) -> str | None:
    """Why a difference from main is not allowed, or None if it is: it has no kind, it shows
    what main hid, it hides whole a text main hid in part, or a held key is still in it."""
    if not kinds_of(scenario, main, now):
        return "no kind"
    if not hides_more(main, now):
        return "shows what main hid"
    if inner(now) == "[REDACTED]" and _MARKER.search(inner(main)):
        return "hides whole what main hid in part"
    keys = () if scenario == "none" else KEYS
    if any(k.lower() in _plain(inner(now)) for k in keys):
        return "a held key shows"
    return None


def changes(
    corpus: list[list[object]], main: dict[str, list[str | None]], now: dict[str, list[str | None]]
) -> list[dict[str, object]]:
    """Each row and scenario where ``now`` differs from ``main``: ``{"scenario", "row", "kinds",
    "now"}``, ``row`` being its place in the corpus."""
    found: list[dict[str, object]] = []
    for scenario in SCENARIOS:
        for i, (before, after) in enumerate(zip(main[scenario], now[scenario], strict=True)):
            if before != after:
                found.append(
                    {
                        "scenario": scenario,
                        "row": i,
                        "kinds": kinds_of(scenario, before, after),
                        "now": after,
                    }
                )
    return found


def main(arguments: list[str]) -> None:
    if "--off" in arguments:
        common._MASKER_KINDS.difference_update(KINDS)
    if "--write" in arguments:
        corpus = rows()
        snapshot = {
            "commit": COMMIT,
            "keys": list(KEYS),
            "short": list(SHORT),
            "user_names": list(USER_NAMES),
            "rows": corpus,
            "returned": everything(corpus),
        }
        SNAPSHOT.write_text(json.dumps(snapshot, indent=1, ensure_ascii=False) + "\n")
        return
    snapshot = json.loads(SNAPSHOT.read_text())
    corpus = snapshot["rows"]
    if "--changes" in arguments:
        table = changes(corpus, snapshot["returned"], everything(corpus))
        CHANGES.write_text(json.dumps(table, indent=1, ensure_ascii=False) + "\n")
        return
    sys.stdout.write(json.dumps(everything(corpus)))


if __name__ == "__main__":
    main(sys.argv[1:])
