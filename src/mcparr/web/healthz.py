"""``GET {url_base}/healthz``: whether MCParr is up, for an uptime monitor (#675).

It needs no login and no token, so its answer is one of two fixed bodies and says nothing else: no
version, no name, no setting, no count and no reason. The reason goes to MCParr's log, for a read
that hangs only once it ends.

Up means that this process answers and that its database can be read. The apps MCParr reads are not
asked, and their state does not count. Nor does a ``config.yaml`` that cannot be applied: MCParr
then goes on with the last good one, and a tool that restarts what is unhealthy would end a server
that works, which could not start again with that file.

Anyone who can reach the port can ask, so one read is shared by every request for
:data:`RESULT_SECONDS`, and no two run at once.
"""

from __future__ import annotations

import logging
import threading
import time
from typing import Final

import anyio
import anyio.to_thread
from starlette.requests import Request
from starlette.responses import JSONResponse, Response

from mcparr.applog import REFUSAL_LOG_SECONDS, CoalescedLog
from mcparr.db import Database, DatabaseError

HEALTH_PATH: Final = "/healthz"
# How long a result is given again before the database is read anew.
RESULT_SECONDS: Final = 5.0
# How long an answer waits for the read, and how long the read waits for a locked database.
ANSWER_SECONDS: Final = 1.0
BUSY_SECONDS: Final = 0.5

_log = logging.getLogger("mcparr.web")


class HealthCheck:
    """The route, and the result it gives until the next read."""

    def __init__(self, db: Database) -> None:
        self._db = db
        self._up = False
        self._until = float("-inf")
        self._turn = anyio.Lock()
        # Its own, so that other slow work in worker threads cannot hold the check up.
        self._threads = anyio.CapacityLimiter(1)
        # Held by a read until it ends, also by one no answer waits for any more: on a disk that
        # hangs, later reads give up at once instead of piling up.
        self._reading = threading.Lock()
        self._say = CoalescedLog(_log, REFUSAL_LOG_SECONDS)

    async def answer(self, request: Request) -> Response:
        if await self._is_up():
            return JSONResponse({"status": "ok"})
        return JSONResponse({"status": "unhealthy"}, status_code=503)

    async def _is_up(self) -> bool:
        async with self._turn:
            if time.monotonic() >= self._until:
                up = False
                with anyio.move_on_after(ANSWER_SECONDS):
                    up = await anyio.to_thread.run_sync(
                        self._read, abandon_on_cancel=True, limiter=self._threads
                    )
                self._up = up
                self._until = time.monotonic() + RESULT_SECONDS
            return self._up

    def _read(self) -> bool:
        """Runs in a worker thread, and so does its log line: the log is kept in the same
        database, and writing to it can wait as long as the read did."""
        if not self._reading.acquire(blocking=False):
            return False
        try:
            began = time.monotonic()
            try:
                self._db.check_readable(busy=BUSY_SECONDS)
            except DatabaseError as error:
                self._say(f"health check failed: {error}")
                return False
            if time.monotonic() - began > ANSWER_SECONDS:
                self._say("health check failed: the database took too long to answer")
            return True
        finally:
            self._reading.release()
