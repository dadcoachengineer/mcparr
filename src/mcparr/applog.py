"""MCParr's own logging (PRD section 8).

Every record passes the R4 redactor before it is written anywhere. Every process writes its records
to the database; the server process also prints them to standard output, as containers expect, and a
stdio process prints them to standard error, because its standard output is the MCP channel.
"""

from __future__ import annotations

import logging
import sqlite3
import sys
from typing import Final, TextIO

from mcparr.db import Database, DatabaseError
from mcparr.safety.redact import redact

LOGGER_NAME: Final = "mcparr"
_FORMAT: Final = "%(asctime)s %(levelname)s %(name)s: %(message)s"


class RedactingFormatter(logging.Formatter):
    """Formats a record, its exception text included, then redacts the whole line."""

    def format(self, record: logging.LogRecord) -> str:
        return redact(super().format(record))


class DatabaseLogHandler(logging.Handler):
    """Writes each redacted record to the shared database's application log."""

    def __init__(self, db: Database, process: str) -> None:
        super().__init__()
        self._db = db
        self._process = process
        self.setFormatter(RedactingFormatter("%(message)s"))

    def emit(self, record: logging.LogRecord) -> None:
        try:
            message = self.format(record)
            self._db.add_log(
                time=record.created,
                level=record.levelname.lower(),
                logger=record.name,
                process=self._process,
                message=message,
            )
        except (DatabaseError, sqlite3.Error):
            self.handleError(record)


def configure_logging(
    db: Database, *, process: str, level: str, stdio: bool, stream: TextIO | None = None
) -> logging.Logger:
    """Set up the ``mcparr`` logger for this process and return it.

    ``stdio`` selects standard error for the console copy; otherwise standard output.
    """
    logger = logging.getLogger(LOGGER_NAME)
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    logger.setLevel(level.upper())
    logger.propagate = False
    console = logging.StreamHandler(stream or (sys.stderr if stdio else sys.stdout))
    console.setFormatter(RedactingFormatter(_FORMAT))
    logger.addHandler(console)
    logger.addHandler(DatabaseLogHandler(db, process))
    return logger
