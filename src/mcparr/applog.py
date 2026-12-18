"""MCParr's own logging (PRD section 8).

Every record passes the R4 redactor before it is written anywhere. Every process writes its records
to the database; the server process also prints them to standard output, as containers expect, and a
stdio process prints them to standard error, because its standard output is the MCP channel.
"""

from __future__ import annotations

import contextlib
import logging
import sys
from typing import Final, TextIO

from mcparr.db import Database
from mcparr.safety.redact import redact_for_log

LOGGER_NAME: Final = "mcparr"
_FORMAT: Final = "%(asctime)s %(levelname)s %(name)s: %(message)s"


class RedactingFormatter(logging.Formatter):
    """Formats a record with its message and its exception and stack text redacted, held values
    included whether or not a tool call is running (#134). The format's own fields (the time, the
    level and the logger's name) are fixed by the code that logs, never text from a service, so
    they are left as they are: a held value or a credential word in them does not hide them, nor
    the start of the message after them (#195)."""

    def format(self, record: logging.LogRecord) -> str:
        # The record is shared by every handler, so what is changed here is put back.
        saved = (record.msg, record.args, record.exc_text, record.stack_info)
        try:
            record.msg = redact_for_log(record.getMessage())
            record.args = None
            if record.exc_info and not record.exc_text:
                record.exc_text = self.formatException(record.exc_info)
            if record.exc_text:
                record.exc_text = redact_for_log(record.exc_text)
            if record.stack_info:
                record.stack_info = redact_for_log(record.stack_info)
            return super().format(record)
        finally:
            record.msg, record.args, record.exc_text, record.stack_info = saved


def _report_failure() -> None:
    """Say a record could not be written, without the record: its text is not redacted yet."""
    if logging.raiseExceptions:
        with contextlib.suppress(OSError, ValueError):
            sys.stderr.write("mcparr: a log record could not be written\n")


class _RedactingStreamHandler(logging.StreamHandler[TextIO]):
    def handleError(self, record: logging.LogRecord) -> None:
        _report_failure()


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
        except Exception:  # noqa: BLE001 - a log call must never raise into the caller
            self.handleError(record)

    def handleError(self, record: logging.LogRecord) -> None:
        _report_failure()


def set_level(level: str) -> None:
    """Apply ``server.log_level`` to the ``mcparr`` logger, at start and on every reload."""
    logging.getLogger(LOGGER_NAME).setLevel(level.upper())


def configure_logging(
    db: Database, *, process: str, level: str, stdio: bool, stream: TextIO | None = None
) -> logging.Logger:
    """Set up the ``mcparr`` logger for this process and return it.

    ``stdio`` selects standard error for the console copy; otherwise standard output. A stdio
    process never logs to standard output. Records of other libraries' loggers (the HTTP client,
    the MCP SDK) at warning or above go to the same console stream, redacted too.
    """
    if stdio and stream is sys.stdout:
        raise ValueError("a stdio process cannot log to standard output")
    logger = logging.getLogger(LOGGER_NAME)
    for handler in list(logger.handlers):
        logger.removeHandler(handler)
        handler.close()
    set_level(level)
    logger.propagate = False
    target = stream or (sys.stderr if stdio else sys.stdout)
    console = _RedactingStreamHandler(target)
    console.setFormatter(RedactingFormatter(_FORMAT))
    logger.addHandler(console)
    logger.addHandler(DatabaseLogHandler(db, process))
    root = logging.getLogger()
    for handler in list(root.handlers):
        root.removeHandler(handler)
        handler.close()
    other = _RedactingStreamHandler(target)
    other.setFormatter(RedactingFormatter(_FORMAT))
    other.setLevel(logging.WARNING)
    root.addHandler(other)
    return logger
