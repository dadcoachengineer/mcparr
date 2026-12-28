"""One process that tries for a place under the caps when a file appears. Its lease always says
it is held, so that only the check inside the transaction stands between two processes."""

from __future__ import annotations

import dataclasses
import sqlite3
import sys
import time
from pathlib import Path

from mcparr.db import DB_FILE, Database
from mcparr.writes.journal import Journal, Refused, new_attempt
from mcparr.writes.lease import Lease
from mcparr.writes.limits import Limits, LimitSettings
from writes.limits_rig import SUBJECT, caps, entry

GO = "go"


class AlwaysHeld(Lease):
    def held_in(self, conn: sqlite3.Connection) -> int | None:
        return 1


def main() -> None:
    data_dir, name = Path(sys.argv[1]), sys.argv[2]
    db = Database(data_dir / DB_FILE)
    journal = Journal(db, process=name, disk_free=lambda path: 10**12)
    lease = AlwaysHeld(db, name)
    limits = Limits(
        db,
        settings=lambda: LimitSettings(caps=caps(3), cooldown_minutes=None),
        disk_free=lambda path: 10**12,
    )
    sys.stdout.write("ready\n")
    sys.stdout.flush()
    deadline = time.monotonic() + 30
    while not (data_dir / GO).exists() and time.monotonic() < deadline:
        time.sleep(0.001)
    taken = 0
    for _ in range(4):
        attempt = new_attempt()
        subject = dataclasses.replace(SUBJECT, attempt=attempt)
        try:
            journal.append_sending(attempt, entry(subject), lease, check=limits.check(subject))
        except Refused:
            continue
        taken += 1
    sys.stdout.write(f"{taken}\n")


if __name__ == "__main__":
    main()
