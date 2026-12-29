"""One server process on a data directory, driven line by line by a test.

Each line in is a JSON command; each line out is its answer. ``requests`` in the data directory
gets one line for each request "sent" to the app.
"""

from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from mcparr.db import DB_FILE, Database
from mcparr.writes import journal as journal_module
from mcparr.writes.journal import Entry, Journal, Refused, new_attempt
from mcparr.writes.lease import Lease

REQUESTS = "requests"
# Made once a row is committed and its head is not yet written.
BETWEEN = "between"
BETWEEN_SECONDS = 1.0


def _stop_between_commit_and_head(marker: Path) -> None:
    write = journal_module._write_head

    def slow(data_dir: Path, head: journal_module.Head) -> None:
        marker.touch()
        time.sleep(BETWEEN_SECONDS)
        write(data_dir, head)

    journal_module._write_head = slow


def main() -> None:
    data_dir, name = Path(sys.argv[1]), sys.argv[2]
    ttl, margin = float(sys.argv[3]), float(sys.argv[4])
    offset = 0.0

    def wall() -> float:
        return time.time() + offset

    db = Database(data_dir / DB_FILE)
    journal = Journal(db, process=name, wall=wall, disk_free=lambda path: 10**12)
    lease = Lease(db, name, ttl=ttl, stale_after=ttl * 0.75, margin=margin, wall=wall)
    epochs: dict[str, int] = {}

    def record() -> str:
        attempt = new_attempt()
        epochs[attempt] = journal.append_sending(
            attempt, Entry(tool="fake_set", target="one-target", declared=()), lease
        )
        return attempt

    def dispatch(attempt: str) -> bool:
        if not journal.fence(attempt, lease, epochs[attempt]):
            return False
        with (data_dir / REQUESTS).open("a") as out:
            out.write(f"{name} {attempt}\n")
        return True

    for line in sys.stdin:
        command = json.loads(line)
        do, attempt = command["do"], command.get("attempt", "")
        offset = command.get("offset", offset)
        answer: object
        try:
            if do == "acquire":
                answer = lease.acquire()
            elif do == "record":
                answer = record()
            elif do == "dispatch":
                answer = dispatch(attempt)
            elif do in ("note", "slow note"):
                if do == "slow note":
                    _stop_between_commit_and_head(data_dir / BETWEEN)
                journal.record("refused", Entry(tool="fake_set"))
                answer = True
            elif do == "recover":
                answer = journal.recover()
            else:
                answer = [row["event"] for row in journal.rows()]
            reply = {"ok": answer}
        except Refused as error:
            reply = {"refused": error.code.value}
        sys.stdout.write(json.dumps(reply) + "\n")
        sys.stdout.flush()


if __name__ == "__main__":
    main()
