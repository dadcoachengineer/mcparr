"""The realistic corpus for Tdarr's move to the shared masker (#333, step 5).

Each row is one question to the kind's own functions: a job report's text as ``tdarr_job`` and
``tdarr_failed`` read it (the error line it gives, and the lines of one job under the budget), a
file's name as a worker shows it and as the kind stores it, and a node's name. The report lines are
what Tdarr, ffmpeg and a plugin write to a job's report, with the paths, addresses, logins and the
held values in the forms they are written. All values are fake, from the documentation address
ranges.

Run it as ``python tests/masking_tdarr.py`` (see :mod:`masking_kinds`).
"""

from __future__ import annotations

from datetime import UTC, datetime

import masking_kinds
from masking_kinds import Answer, Row

from mcparr.kinds import tdarr as td
from mcparr.safety.redact import holding

KIND = "tdarr"
KEY = "fake-api-key-0000"
FILES = (
    "/mnt/media/Movies/Example Movie (2019)/Example Movie (2019).mkv",
    "/media/tv/Show Name/Season 01/Show Name - S01E02 - Pilot.mkv",
    "/mnt/media/TV/Plex Show/S02/plex.show.s02e05.1080p.web.h264-kogi.mkv",
    "C:\\Media\\Movies\\Example Movie (2019)\\movie.mkv",
    "\\\\nas\\media\\tv\\Show\\Show.S01E01.mkv",
    "/media/john.doe@example.org/home videos/clip 2019.mp4",
    "/home/mcparr/media/dashboard/clip.mkv",
    "/data/Movies/Admin Of The Dead (2020)/Admin.Of.The.Dead.2020.1080p.BluRay.x264-GRP.mkv",
)
LIBRARIES = ("Movies", "TV Shows", "Plex Movies", "Documentaries (admin)", "Home Videos")
NODES = ("MainNode", "node-192-0-2-20", "gpu-node", "admin-node", "Plex Transcoder", "Basement NUC")

# A line of a report, with {file} where Tdarr writes a path.
LINES = (
    "Tdarr_Plugin_MC93_Migz1FFMPEG: File is not in the right container, will transcode",
    "Job Id: AbCdEfGh1  Worker[abc123] started on Node[MainNode]",
    "Node[MainNode]:Worker[quiet-bird]:Starting health check for {file}",
    'MainNode:Node[MainNode]:Worker[quiet-bird]:Transcode of "{file}" failed with code 1',
    'Running ffmpeg: /usr/local/bin/ffmpeg -i "{file}" -map 0 -c copy "/temp/out.mkv"',
    "ffmpeg -y -i '{file}' -c:v libx265 -crf 22 /temp/tdarr-workDir-ABC/out.mkv",
    "frame= 8206 fps=593 q=-0.0 Lsize=N/A time=00:21:46.05 bitrate=N/A speed=94.3x",
    "[h264 @ 0x5581c4d2a100] error while decoding MB 12 34, bytestream -5",
    "[mov,mp4,m4a,3gp,3g2,mj2 @ 0x56304c8d0] moov atom not found",
    "{file}: Invalid data found when processing input",
    "Cli error: Conversion failed!",
    "Health check failed: ffmpeg exited with code 69 (Too many packets buffered for output "
    "stream 0:1)",
    "Plugin error: TypeError: Cannot read properties of undefined (reading 'streams')",
    "    at Object.plugin (/app/server/Tdarr/Plugins/Local/Tdarr_Plugin_local_x.js:42:17)",
    "Error: ENOENT: no such file or directory, open '{file}'",
    "Error: EACCES: permission denied, rename '/temp/tdarr-workDir-ABC/out.mkv' -> '{file}'",
    "Copied output to {file}",
    "Sending job to Node: MainNode",
    "File {file} has been transcoded successfully",
    "Request to http://192.0.2.10:8265/api/v2/cruddb failed with 401 (x-api-key: " + KEY + ")",
    "Connection to server 192.0.2.10:8266 lost; node mcparr-node reconnecting",
    "Node registered from 192.0.2.20 as InternalNode (user admin)",
    "Tdarr_Plugin_x: Sending notification to https://hooks.example.com/services/T000/B000/XXXXXXXX",
    "Stream #0:0(eng): Video: h264 (High), yuv420p(tv, bt709, progressive), 1920x1080, 23.98 fps",
    '{"nodeName":"MainNode","nodeID":"abc","config":{"serverIP":"192.0.2.10","serverPort":"8266"}}',
    'fileVfileVersionLogJSONString:{"_id":"{file}","file":"x.mkv"}',
    "Using cache folder /temp/tdarr-workDir-AbCdEf for job",
    "ERROR: failed to open {file}",
    "Worker quiet-bird (transcodegpu) stalled for 600 s; cancelling job for {file}",
    "Plex scan requested for http://192.0.2.15:32400/library/sections/1/refresh?X-Plex-Token="
    + KEY,
    "Sonarr rescan: POST http://192.0.2.16:8989/api/v3/command (apikey "
    "ab12cd34ef56ab12cd34ef56ab12cd34)",
    "user admin cancelled the job from 192.0.2.50",
    "Notification sent to jdoe@example.org",
    "Library 'Movies' schedule: slot Thur:23-00 is off; skipping",
    "Plex Show S02E05 is already in the wanted codec",
    "Authorization: Bearer fake-token-0000",
    "Request headers: X-Api-Key:" + KEY + ", Accept: */*",
)
# The held keys in the forms a report writes them.
FORMS = (
    f"error: key {KEY}",
    f"error: key {KEY.upper()}",
    "error: key fake%2Dapi%2Dkey%2D0000",
    "error: key fake\\u002dapi-key-0000",
    "error: key fake&#45;api-key-0000",
    "error: key fake-api\u200b-key-0000",
    "error: login admin password fake-password-0000",
    "error: the key ab12cd34ef56ab12cd34ef56ab12cd34 in "
    "/media/ab12cd34ef56ab12cd34ef56ab12cd34/x.mkv",
    "x" * 2040 + f" error: key {KEY} tail",
)
REPORTS = (
    "2025-12-06T05:46:40.000Z fp:Node[node-busy-1]:Worker[w]:Job start\n"
    'Running: ffmpeg -i "/media/shows/Example Show/Example Show S01E02.mkv" out.mkv\n'
    f"Plugin log: notify jdoe@example.org 192.0.2.77 http://203.0.113.5/x?apikey={KEY}\n"
    "No errors in stream 0:1\n"
    "[hevc @ 0x55d0] Error while decoding stream #0:0: Invalid data found\n"
    "Conversion failed!\n\n"
    "2025-12-06T05:47:40.000Z fp:Node[node-busy-1]:Worker[w]:Job end\n   ",
    "Health check\nffprobe: error reading header\nuser admin on Library 'Movies' (plex)\n",
    "frame=  100 fps= 60 q=28.0 size= 1024kB time=00:00:04.00 bitrate=1677.7kbits/s speed=2.5x\n"
    "frame=  200 fps= 60 q=28.0 size= 2048kB time=00:00:08.00 bitrate=1677.7kbits/s speed=2.5x\n"
    "Too many packets buffered for output stream 0:1.\nCli error: Conversion failed!",
)


def rows() -> list[Row]:
    found: list[Row] = []
    for line in LINES:
        for path in FILES[: 4 if "{file}" in line else 1]:
            found.append(["report", line.replace("{file}", path)])
    found.extend(["report", line] for line in FORMS)
    found.extend(["report", line] for line in masking_kinds.LOGINS)
    found.extend(["job", report] for report in REPORTS)
    found.append(["job", "\n".join(FORMS[:6] + LINES[:12])])
    found.extend(["file", path] for path in FILES)
    found.extend(["stored", path] for path in FILES)
    found.extend(["node", name] for name in NODES)
    found.extend(["library", name] for name in LIBRARIES)
    return found


def answer(row: Row) -> Answer:
    """What the kind's own function gives for one row."""
    how, value = row
    assert isinstance(value, str)
    if how in ("report", "job"):
        name = td.ReportName(name="r", kind="transcode", job_id="j1", started=None)
        report = {"text": value, "jobRecord": {"status": "Transcode error"}}
        job = td._bounded_job_report(name, report, 50, [td.LINES_BUDGET])
        return [str(td._report_error(report) or ""), str(job.error or ""), *job.lines]
    if how == "file":
        return td._file_name(value)
    if how == "stored":
        return td._stored_name(value)
    if how == "library":
        return td._library("lib-1", {"name": value}).name
    assert how == "node"
    clock = td.Clock(now=datetime(2026, 12, 20, tzinfo=UTC), zone=None)
    return td._node({"nodeName": value}, clock).name


def returned(corpus: list[Row], scenario: str) -> list[Answer]:
    with holding(masking_kinds.held(scenario)):
        return [answer(row) for row in corpus]


if __name__ == "__main__":
    masking_kinds.cli(KIND, rows(), returned)
