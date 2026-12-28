"""A server killed at every point from the journal's row to the answer of a confirmation: the app
sees at most one request, a later start sends nothing for the same code, and the journal never says
less than may have happened."""

from __future__ import annotations

import json
import os
import signal
import subprocess
import sys
import threading
import time
from collections.abc import Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest

from mcparr.writes.journal import Journal
from mcparr.writes.preview import MAY_HAVE_SENT_BEFORE
from writes.confirm_rig import confirmed, events, running
from writes.preview_rig import Rig, said
from writes.test_action_sonarr import SERIES, STATUS

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


class App:
    """A Sonarr on a local port that counts what would change it."""

    def __init__(self) -> None:
        self.series: dict[str, Any] = dict(SERIES)
        self.changes: list[bytes] = []
        self.kill: int | None = None

    def handler(self) -> type[BaseHTTPRequestHandler]:
        app = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args: Any) -> None:
                pass

            def answer(self, status: int, body: object) -> None:
                data = json.dumps(body).encode()
                self.send_response(status)
                self.send_header("content-type", "application/json")
                self.send_header("content-length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

            def do_GET(self) -> None:
                self.answer(200, STATUS if self.path.endswith("status") else app.series)

            def do_PUT(self) -> None:
                sent = self.rfile.read(int(self.headers["content-length"]))
                app.changes.append(sent)
                app.series["monitored"] = json.loads(sent)["monitored"]
                if app.kill is not None:
                    os.kill(app.kill, signal.SIGKILL)
                    return
                self.answer(202, [app.series])

        return Handler


@pytest.fixture
def app() -> Iterator[tuple[App, int]]:
    found = App()
    server = ThreadingHTTPServer(("127.0.0.1", 0), found.handler())
    thread = threading.Thread(target=server.serve_forever)
    thread.start()
    try:
        yield found, server.server_address[1]
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


# The point, the requests the app saw, and the journal's rows as the dead process left them.
POINTS = {
    "before the row": (0, []),
    "after the row": (0, [("sending", None)]),
    "at the last look": (0, [("sending", None)]),
    "after the last look": (0, [("sending", None)]),
    "app": (1, [("sending", None)]),
    "after the answer": (1, [("sending", None)]),
    "before the end is written": (1, [("sending", None)]),
    "after the end is written": (1, [("sending", None), ("settled", "applied")]),
    "before the answer is kept": (1, [("sending", None), ("settled", "applied")]),
    "before the answer is given": (1, [("sending", None), ("settled", "applied")]),
}


@pytest.mark.parametrize("point", POINTS)
async def test_a_process_killed_here_sends_at_most_once(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, app: tuple[App, int], point: str
) -> None:
    sonarr, port = app
    sent, left = POINTS[point]
    data = tmp_path / "data"
    child = Path(__file__).with_name("confirm_child.py")
    process = subprocess.Popen(
        [sys.executable, str(child), str(data), str(port), point],
        env={**os.environ, "PYTHONPATH": str(child.parents[1]), "PYTHONDONTWRITEBYTECODE": "1"},
        stderr=subprocess.PIPE,
    )
    if point == "app":
        sonarr.kill = process.pid
    _, errors = process.communicate(timeout=60)
    assert process.returncode == -signal.SIGKILL, errors.decode()[-2000:]
    assert len(sonarr.changes) == sent

    rig = Rig(data, monkeypatch, lease=False)
    assert events(rig) == left
    kept = json.loads((data / "call.json").read_text())
    rig.values = kept["values"]
    # A later process: what was left open is ended as unknown once it is old enough.
    Journal(rig.db, wall=lambda: time.time() + 3600).recover()
    async with running(rig) as c:
        result = await c.call(confirmed(kept["code"]))
    assert len(sonarr.changes) == sent
    assert MAY_HAVE_SENT_BEFORE in said(result)
    assert "Nothing was sent" not in said(result)
    if left == [("sending", None)]:
        assert events(rig)[:2] == [("sending", None), ("settled", "unknown")]
