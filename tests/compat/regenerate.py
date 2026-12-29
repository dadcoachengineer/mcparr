"""Make ``fixtures/`` again: ``python tests/compat/regenerate.py`` (needs the tags of the releases
in ``OLDER``, and calls nothing but this machine).

Each release runs for real on an empty data folder, against a made-up Sonarr. It is set up, used
and stopped as an owner would: an administrator, an instance, settings of the web interface,
tokens and tool calls. Its randomness is a counter (launcher.py), so every secret in the files is
plainly fake. Then 0.6.3 is run on a copy of each folder, and what it answers is kept.
Name releases as arguments to make only their folders.
"""

from __future__ import annotations

import json
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
from collections.abc import Sequence
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

from compat.folders import FILES, FIXTURES, PORT  # noqa: E402
from compat.releases import (  # noqa: E402
    API_KEY,
    OLDER,
    ORIGIN,
    PATIENCE,
    Release,
    Server,
    fake_sonarr,
    older_release,
)

PASSWORD = "fake-password-0000"
CONFIG = "server:\n  http_transport:\n    enabled: true\n"


def use(release: Release, server: Server, data: Path, port: int) -> dict[str, object]:
    setup = (data / "setup-token").read_text().strip()
    body = {"token": setup, "username": "admin", "password": PASSWORD}
    cookie = server.signed_in(
        server.http.post("/api/v1/setup", json=body, headers={"origin": ORIGIN})
    )
    instance = {
        "kind": "sonarr",
        "name": "sonarr-main",
        "url": f"http://127.0.0.1:{port}",
        "credential": {"api_key": {"source": "stored", "value": API_KEY}},
        "options": {},
    }
    revision = server.web("GET", "/instances")["revision"]
    server.web("POST", "/instances", revision=revision, instance=instance)

    revision = server.web("GET", "/settings/general")["revision"]
    settings = {"http_transport": {"enabled": True}, "activity_retention_days": 60}
    general = server.web("GET", "/settings/general")["server"]
    server.web("PUT", "/settings/general", revision=revision, server={**general, **settings})
    revision = server.web("GET", "/tools")["revision"]
    switches = {"default": "enabled", "overrides": {"sonarr_calendar": "disabled"}}
    server.web("PUT", "/tools", revision=revision, tools=switches)
    revision = server.web("GET", "/settings/masking")["revision"]
    server.web(
        "PUT", "/settings/masking", revision=revision, services={"sonarr": {"file_path": "mask"}}
    )

    made = release.run(data, "token", COMPAT_FAKE_RANDOMNESS="1")
    assert made.returncode == 0, made.stderr
    tokens = {"default": made.stdout.strip()}
    if release.version != "0.5.0":
        for name, expires in (("laptop", "never"), ("kiosk", "1y")):
            revision = server.web("GET", "/settings/tokens")["revision"]
            answer = server.web(
                "POST", "/settings/tokens", name=name, expires=expires, revision=revision
            )
            tokens[name] = answer["token"]
    for value in tokens.values():
        server.await_token(value)
        for tool in ("stack_health", "sonarr_status"):
            assert not server.call(value, tool).get("isError")
    return {"made_at": time.time(), "password": PASSWORD, "cookie": cookie, "tokens": tokens}


# Rows that using a release as above does not make, written by the release's own code.
ROWS = """
import sys, time
from pathlib import Path
from mcparr.db import Database

db = Database(Path(sys.argv[1]))
db.record_login_rejection("sonarr-main", "fake-hmac-0000")
db.memory_write("sonarr", "sonarr-main", {"fake-key-0000": "fake-value-0000"}, max_rows=10)
db.save_export_cursor("fake-destination-0000", "activity", 1)
if hasattr(db, "note_token_names"):
    # Of a token Activity holds a call of: a name of any other is pruned by design.
    db.note_token_names({max(db.token_last_calls()): "fake-name-0000"}, time.time())
"""


def add_rows(release: Release, data: Path) -> None:
    command = [sys.executable, "-P", "-c", ROWS, str(data / "mcparr.db")]
    subprocess.run(command, env=release.environment(), check=True, timeout=PATIENCE)


def dump(data: Path) -> str:
    conn = sqlite3.connect(data / "mcparr.db")
    try:
        return "\n".join(conn.iterdump()) + "\n"
    finally:
        conn.close()


def make(version: str, work: Path, newest: Release, port: int) -> str:
    release = older_release(version, work / version)
    data = work / version / "data"
    data.mkdir(mode=0o700)
    (data / "config.yaml").write_text(CONFIG, encoding="utf-8")
    (data / "config.yaml").chmod(0o600)
    with release.serve(data, COMPAT_FAKE_RANDOMNESS="1") as server:
        known = use(release, server, data, port)
    add_rows(release, data)

    copy = work / version / "copy"
    shutil.copytree(data, copy)
    tokens = known["tokens"]
    assert isinstance(tokens, dict)
    with newest.serve(copy) as server:
        answered = {
            era: list(server.wire(tokens["default"], era)) for era in ("handshake", "modern")
        }

    out = FIXTURES / version
    shutil.rmtree(out, ignore_errors=True)
    out.mkdir(parents=True)

    def scrub(text: str) -> str:
        return text.replace(f"127.0.0.1:{port}", f"127.0.0.1:{PORT}").replace(str(data), "/config")

    for name, kept in FILES.items():
        if (data / name).exists():
            (out / kept).write_text(scrub((data / name).read_text()), encoding="utf-8")
    (out / "database.sql").write_text(scrub(dump(data)), encoding="utf-8")
    (out / "known.json").write_text(json.dumps(known, indent=2) + "\n", encoding="utf-8")
    return json.dumps(answered, indent=2) + "\n"


def main(versions: Sequence[str]) -> None:
    with tempfile.TemporaryDirectory() as temp, fake_sonarr() as app:
        work = Path(temp)
        newest = older_release("0.6.3", work / "answering")
        answered = set()
        for version in versions or OLDER:
            answered.add(make(version, work, newest, app.port))
            sys.stdout.write(f"made fixtures/{version}\n")
    # The folders are set up alike, so 0.6.3 says the same on each: one file holds it.
    (answers,) = answered
    (FIXTURES / "answers-0.6.3.json").write_text(answers, encoding="utf-8")


if __name__ == "__main__":
    main(sys.argv[1:])
