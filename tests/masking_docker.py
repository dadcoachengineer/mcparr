"""The realistic corpus for Docker's move to the shared masker (#333, step 6).

Each row is one question to the kind's own functions: the log lines of a container as ``parse_logs``
reads a framed answer (and a TTY's), a health check's output, and the names, images, labels,
networks, mounts and errors that ``docker_containers`` and ``docker_container`` return. The lines
are what apps write to a container's log, with addresses, logins, header lines and the held values
in the forms an app writes them. All values are fake, from the documentation address ranges.

Run it as ``python tests/masking_docker.py`` (see :mod:`masking_kinds`).
"""

from __future__ import annotations

import struct

import masking_kinds
from masking_kinds import Answer, Row

from mcparr.kinds import docker as dk
from mcparr.safety.redact import holding

KIND = "docker"
KEY = "fake-api-key-0000"

# What an app writes to its log, one line each.
LINES = (
    "[Info] RssSyncService: Starting RSS Sync",
    "[Error] DownloadClientBase: Unable to connect to qBittorrent. Http request timed out at "
    "http://192.0.2.10:8080/api/v2/app/webapiVersion",
    "[Error] Torznab: Unable to connect to indexer. (Name or service not known: "
    "tracker.example.net:443)",
    f"[Info] RadarrErrorPipeline: Request failed GET "
    f"/api/v3/movie/lookup?term=tmdb:603&apikey={KEY}",
    f"[Info] HttpClient: GET http://192.0.2.10:7878/api/v3/system/status?apikey={KEY} failed",
    "[v4.0.9.2244] System.Net.Http.HttpRequestException: Connection refused (192.0.2.10:8080)",
    "   at NzbDrone.Common.Http.Dispatchers.ManagedHttpDispatcher.GetResponseAsync(HttpRequest "
    "r) in "
    "./Sonarr.Common/Http/Dispatchers/ManagedHttpDispatcher.cs:line 117",
    "2026-12-20 10:15:02 : INFO :: Tautulli Activity :: Processing session for user jdoe "
    "(192.0.2.50)",
    "requests.exceptions.ConnectionError: HTTPConnectionPool(host='192.0.2.10', port=8989): "
    "Max retries",
    '192.0.2.50 - - [20/Dec/2026:10:15:02 +0000] "GET /api/v2/sync/maindata?rid=42 HTTP/1.1" '
    "200 1234",
    f'198.51.100.7 - - [20/Dec/2026:10:15:02 +0000] "GET /api/v3/queue?apikey={KEY} HTTP/1.1" '
    f"401 52",
    "2026/12/20 10:15:02 [error] 31#31: connect() failed (111: Connection refused) while "
    "connecting "
    'to upstream, client: 192.0.2.50, server: media.example.net, request: "GET /sonarr/ HTTP/1.1"',
    '{"level":"error","time":"2026-12-20T10:15:02Z","message":"failed to '
    'login","user":"admin","ip":"192.0.2.50"}',
    '2026-12-20 10:15:02.123 UTC [100] FATAL:  password authentication failed for user "admin"',
    "2026-12-20 10:15:02.123 UTC [100] LOG:  connection received: host=192.0.2.50 port=51234",
    f"Plex Media Server: Request: [192.0.2.50:51234] GET /library/sections?X-Plex-Token={KEY} "
    f"(4 live)",
    "Plex Media Server: Library 'Movies' scan completed: 1204 items added in 18s",
    "Jellyfin.Api.Auth.CustomAuthenticationHandler: Authentication failed for user admin from "
    "192.0.2.50",
    "qBittorrent: WebUI: Authentication failure. Reason: invalid credentials. IP: 192.0.2.50, "
    "username: admin",
    "(N) 2026-12-20T10:15:02 - Torrent: 'Movie.Name.2021.1080p.BluRay.x264-GRP' finished "
    "downloading",
    "Tracker 'http://tracker.example.net:2710/ab12cd34ef56ab12cd34ef56ab12cd34/announce' "
    "returned 'unregistered'",
    "s6-rc: info: service init-adduser successfully started",
    "sshd[231]: Failed password for invalid user admin from 192.0.2.50 port 51234 ssh2",
    "Automation: ERROR [components.sonarr] Failed to fetch data: "
    "http://192.0.2.10:8989/api (user admin)",
    "ERROR: duplicate key value violates unique constraint DETAIL: Key "
    "(email)=(jdoe@example.org) already exists.",
    "mail: relay=mail.example.net[192.0.2.25]:587, to=<jdoe@example.org>, status=sent",
    "Listening on :8080 and on [2001:db8::5]:8443",
    "Server running at http://0.0.0.0:3000/ (admin: dashboard)",
    "Backup completed: /config/Backups/scheduled/sonarr_backup_v4.0.9.2244.zip (12.5 MB)",
    # Header lines, with and without a space after the colon.
    f"Request headers: X-Api-Key: {KEY}, Accept: */*",
    f"Request headers: X-Api-Key:{KEY}, Accept: */*",
    "Authorization: Bearer fake-token-0000",
    "Cookie: SID=fake-session-0000; theme=dark",
    # The held keys in the forms an app writes them.
    f"key {KEY}",
    f"key {KEY.upper()}",
    "key fake%2Dapi%2Dkey%2D0000",
    "key fake\\u002dapi-key-0000",
    "key fake&#45;api-key-0000",
    "key fake&#x2d;api-key-0000",
    "key fake-api\u200b-key-0000",
    "key ab12cd34ef56ab12cd34ef56ab12cd34 and AB12CD34EF56AB12CD34EF56AB12CD34",
    "login admin password fake-password-0000",
    # Short passwords and user names that are words.
    "Admin console, dashboard and plex",
    "The mediaplex service and the moviesite",
    "Download client plex-dl failed",
    # Where a long line is cut, and a stream's first line that begins in a value.
    "Unable to connect to the download client, " * 220 + f"key {KEY} after retries",
    "x" * 8170 + f" key {KEY} tail",
    "-api-key-0000 was refused by 192.0.2.10",
    "key-0000 was refused by 192.0.2.10",
)

HEALTH = (
    "curl: (7) Failed to connect to localhost port 8989 after 0 ms: Connection refused",
    '{"status":"ok","version":"4.0.9.2244"}',
    "wget: can't connect to remote host (192.0.2.15): Connection refused",
    f"curl -fsS http://localhost:7878/ping?apikey={KEY} failed: 401",
    "HTTP/1.1 401 Unauthorized\nX-Api-Key: fake-api-key-0000\nContent-Length: 0",
    "pg_isready: /var/run/postgresql:5432 - no response; user admin",
    f"{KEY}",
    "y" * 4090 + KEY,
    "y" * 4093 + KEY,
)

NAMES = (
    "sonarr",
    "mcparr-socket-proxy",
    "plex",
    "movies-hd",
    "admin-panel",
    "dashboard",
    "tautulli_1",
    "fake-api-key-0000-sidecar",
)
IMAGES = (
    "lscr.io/linuxserver/sonarr:latest",
    "plexinc/pms-docker:latest",
    "ghcr.io/example/mcparr:0.4.3",
    "registry.example.net:5000/team/dashboard:2024-12",
    "ghcr.io/example/app@sha256:" + "ab" * 32,
    "movies/library:1",
)
STATUSES = ("Up 3 hours (healthy)", "Exited (137) 2 hours ago", "Restarting (1) 8 seconds ago")
NETWORKS = ("bridge", "media_default", "plex_net", "dashboard_net")
MOUNTS = ("/config", "/data/movies", "/media/Movies", "/var/run/docker.sock", "/srv/admin/uploads")
ERRORS = (
    'OCI runtime create failed: exec: "/entrypoint.sh": permission denied: unknown',
    'Error response from daemon: Get "https://registry.example.net:5000/v2/": dial tcp '
    "192.0.2.80:5000: connect: connection refused",
    "pull access denied for ghcr.io/example/mcparr, repository does not exist",
    f"failed to start with token {KEY} for user admin",
)


# What the shared masker hides that main did not, each with the reason (#333, step 6). A row is
# listed in ``data/kinds_docker_changes.json`` with the first reason its parts hold.
# A held key written in a form main does not read.
FORMS = frozenset(
    line
    for line in LINES
    if line.startswith("key fake") and any(mark in line for mark in ("%2D", "\\u002d", "&#"))
)
# A short held word (a credential of four characters or more, or a user name) found in any case
# and inside a word, as the masker finds it.
SHORT_WORDS = frozenset(
    {
        "Admin console, dashboard and plex",
        "The mediaplex service and the moviesite",
        "plexinc/pms-docker:latest",
        "/media/Movies",
    }
    | {line for line in LINES if "Plex Media Server" in line}
)
# A first line of its stream that is longer than the cut at 8 KiB: both of its edges are unsure, and
# the masker takes one edge at a time, so with values held it is not shown.
LONG_FIRST = frozenset(line for line in LINES if len(line) > dk.MAX_LINE_BYTES - 100)
REASONS = {
    "a held form main does not read": FORMS,
    "a short held word, in any case and inside a word": SHORT_WORDS,
    "a first line of a stream cut at 8 KiB": LONG_FIRST,
}


def why(row: Row) -> str | None:
    """The reason the shared masker hides more of ``row`` than main did, or None."""
    texts = [t for part in row for t in (part if isinstance(part, list) else [part])]
    for reason, lines in REASONS.items():
        if any(t in lines for t in texts):
            return reason
    return None


def rows() -> list[Row]:
    found: list[Row] = []
    for line in LINES:
        found.append(["log", [line], False])
    # A few answers of several lines, with a TTY's and a stream's own, and a line Docker split.
    found.extend(["log", [line], False] for line in masking_kinds.LOGINS)
    found.append(["log", [LINES[1], LINES[3], LINES[16], LINES[36]], False])
    found.append(["log", [LINES[1], LINES[3], LINES[16]], True])
    found.extend(["health", text] for text in HEALTH)
    found.extend(["name", text] for text in NAMES)
    found.extend(["image", text] for text in IMAGES)
    found.extend(["status", text] for text in STATUSES)
    found.append(["compose", "media", "plex"])
    found.append(["compose", "dashboard", "sonarr"])
    found.extend(["network", text] for text in NETWORKS)
    found.extend(["mount", text] for text in MOUNTS)
    found.extend(["error", text] for text in ERRORS)
    return found


def frame(stream: int, payload: bytes) -> bytes:
    return struct.pack(">BxxxI", stream, len(payload)) + payload


def answer(row: Row) -> Answer:
    """What the kind's own function gives for one row."""
    how, *args = row
    if how == "log":
        lines, tty = args
        assert isinstance(lines, list)
        stamps = [f"2026-12-20T10:15:{n:02d}.000000000Z" for n in range(len(lines))]
        body = "".join(f"{s} {line}\n" for s, line in zip(stamps, lines, strict=True)).encode()
        content = body if tty else frame(1, body)
        return [str(line.text) for line in dk.parse_logs(content, bool(tty), 100)]
    (value,) = args[:1]
    assert isinstance(value, str)
    if how == "health":
        return dk._health_message(value)
    if how == "name":
        return dk._name(f"/{value}")
    if how == "image":
        return [str(part) for part in dk._image(value)]
    if how == "status":
        return dk._summary({"Status": value}).status
    if how == "compose":
        project, service = dk._compose({dk.COMPOSE_PROJECT: value, dk.COMPOSE_SERVICE: args[1]})
        return [str(project), str(service)]
    if how == "network":
        nets: dict[str, object] = {"NetworkSettings": {"Networks": {value: {}}}}
        return list(dk._detail("main", nets).networks)
    if how == "mount":
        return [
            str(m.destination)
            for m in dk._detail("main", {"Mounts": [{"Destination": value}]}).mounts
        ]
    assert how == "error"
    return dk._detail("main", {"State": {"Error": value}}).error


def returned(corpus: list[Row], scenario: str) -> list[Answer]:
    with holding(masking_kinds.held(scenario)):
        return [answer(row) for row in corpus]


if __name__ == "__main__":
    masking_kinds.cli(KIND, rows(), returned)
