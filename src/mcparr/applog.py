"""MCParr's own logging (PRD section 8).

Every record is masked (:func:`~mcparr.safety.masker.mask_for_log`) before it is written anywhere.
Every process writes its records to the database; the server process also prints them to standard
output, as containers expect, and a stdio process prints them to standard error, because its
standard output is the MCP channel.
"""

from __future__ import annotations

import contextlib
import copy
import logging
import sys
import threading
import time
from collections.abc import Callable, Iterator
from typing import Final, TextIO

from mcparr.db import Database
from mcparr.safety.masker import mask_for_log
from mcparr.safety.redact import REDACTED

LOGGER_NAME: Final = "mcparr"
_FORMAT: Final = "%(asctime)s %(levelname)s %(name)s: %(message)s"

# A record logged while one is being written (by the masker, a stream, the database) waits for it,
# and one more round of them is allowed this many times before the rest is dropped and counted.
MAX_ROUNDS: Final = 8
_FAILED_TEXT: Final = "[log text withheld: it could not be formatted or masked]"
_FAILURE_SECONDS: Final = 60.0

_RAW: Final = "_mcparr_raw"
_MASKED: Final = "_mcparr_masked"
_Parts = tuple[str, str | None, str | None]


def _says_failure(error: BaseException, what: str, last: list[float]) -> None:
    """Say, at most once a minute, that a record could not be ``what``, without its text."""
    now = time.monotonic()
    if last and now - last[0] < _FAILURE_SECONDS:
        return
    last[:] = [now]
    if logging.raiseExceptions:
        with contextlib.suppress(OSError, ValueError):
            sys.stderr.write(f"mcparr: a log record was {what} ({type(error).__name__})\n")


_MASK_FAILED: Final[list[float]] = []


def _masked_text(text: str) -> str:
    """``text`` masked for the log, or, where the masker fails, the marker alone: a record is
    written whole as that, never as it came."""
    try:
        return mask_for_log(text)
    except Exception as error:  # noqa: BLE001 - whatever fails, the text is not written as it is
        _says_failure(error, "masked whole because masking it failed", _MASK_FAILED)
        return REDACTED


def _key(record: logging.LogRecord) -> tuple[object, ...]:
    return (record.msg, record.args, record.exc_info, record.exc_text, record.stack_info)


def _cached(record: logging.LogRecord, name: str, make: Callable[[], _Parts]) -> _Parts:
    """What ``make`` gave for ``record``, kept on it while its text is the same objects: every
    handler of a record then shares one masking of it."""
    kept = record.__dict__.get(name)
    key = _key(record)
    if kept is not None and all(a is b for a, b in zip(kept[0], key, strict=True)):
        parts: _Parts = kept[1]
        return parts
    parts = make()
    record.__dict__[name] = (key, parts)
    return parts


def raw_parts(record: logging.LogRecord, formatter: logging.Formatter) -> _Parts:
    """A record's message, exception text and stack text as they came, before masking."""

    def make() -> _Parts:
        try:
            message = record.getMessage()
        except Exception as error:  # noqa: BLE001 - a record that cannot be formatted is still written
            message = f"[log message could not be formatted: {type(error).__name__}]"
        exc = record.exc_text
        if record.exc_info and not exc:
            try:
                exc = formatter.formatException(record.exc_info)
            except Exception as error:  # noqa: BLE001 - as above
                exc = f"[exception could not be formatted: {type(error).__name__}]"
        return message, exc or None, record.stack_info or None

    return _cached(record, _RAW, make)


def masked_parts(record: logging.LogRecord, formatter: logging.Formatter) -> _Parts:
    """A record's message, exception text and stack text, each masked (see :func:`mask_for_log`)."""
    raw = raw_parts(record, formatter)

    def make() -> _Parts:
        message, exc, stack = raw
        return (
            _masked_text(message),
            None if exc is None else _masked_text(exc),
            None if stack is None else _masked_text(stack),
        )

    return _cached(record, _MASKED, make)


class RedactingFormatter(logging.Formatter):
    """Formats a record with its message and its exception and stack text masked, held values
    included whether or not a tool call is running (#134). The format's own fields (the time, the
    level and the logger's name) are fixed by the code that logs, never text from a service, so
    they are left as they are: a held value or a credential word in them does not hide them, nor
    the start of the message after them (#195)."""

    def format(self, record: logging.LogRecord) -> str:
        message, exc, stack = masked_parts(record, self)
        # The record is shared by every handler, so what is formatted is a copy of it, whose
        # exception is the masked text and nothing the formatter could write unmasked.
        shown = copy.copy(record)
        shown.msg, shown.args = message, None
        shown.exc_info, shown.exc_text, shown.stack_info = None, exc, stack
        return super().format(shown)


def _report_failure() -> None:
    """Say a record could not be written, without the record: its text is not redacted yet."""
    if logging.raiseExceptions:
        with contextlib.suppress(OSError, ValueError):
            sys.stderr.write("mcparr: a log record could not be written\n")


class _Rounds(threading.local):
    """The records this thread is writing: none while idle, and those logged during a write."""

    busy = False
    round = 0

    def __init__(self) -> None:
        self.waiting: list[tuple[_MaskedHandler, logging.LogRecord, int]] = []


_ROUNDS: Final = _Rounds()
_DROPPED: Final[list[float]] = []


class _MaskedHandler(logging.Handler):
    """A handler that writes each record with its text masked (see :class:`RedactingFormatter`).

    A record logged while this thread writes another (masking it, writing it) waits until that one
    is written, so masking can log and fail to log without end, and none is lost nor written
    unmasked. A record the masker fails on is written whole as the marker."""

    def _line(self, record: logging.LogRecord) -> str:
        return self.format(record)

    def _write(self, line: str, record: logging.LogRecord) -> None:
        raise NotImplementedError

    def emit(self, record: logging.LogRecord) -> None:
        if _ROUNDS.busy:
            if _ROUNDS.round >= MAX_ROUNDS:
                _says_failure(
                    RecursionError(), "dropped: logging it was caused by logging", _DROPPED
                )
            else:
                _ROUNDS.waiting.append((self, record, _ROUNDS.round + 1))
            return
        self._guarded(self._emit, record)

    def _guarded(
        self, write: Callable[[logging.LogRecord], None], record: logging.LogRecord
    ) -> None:
        """``write(record)``, then each record that was logged meanwhile, in the order logged."""
        state = _ROUNDS
        state.busy = True
        try:
            write(record)
            while state.waiting:
                handler, waiting, state.round = state.waiting.pop(0)
                if not handler._take():
                    continue
                try:
                    handler._emit(waiting)
                finally:
                    handler.release()
        finally:
            state.busy, state.round = False, 0
            state.waiting.clear()

    def _take(self) -> bool:
        """Take the handler's lock; False to leave this record out."""
        self.acquire()
        return True

    def _emit(self, record: logging.LogRecord) -> None:
        try:
            self._write(self._line(record), record)
        except Exception:  # noqa: BLE001 - a log call must never raise into the caller
            self.handleError(record)


class _RedactingStreamHandler(_MaskedHandler):
    def __init__(self, stream: TextIO | None = None) -> None:
        super().__init__()
        self.stream = stream if stream is not None else sys.stderr
        self.terminator = "\n"

    def _write(self, line: str, record: logging.LogRecord) -> None:
        self.stream.write(line + self.terminator)
        self.flush()

    def flush(self) -> None:
        self.acquire()
        try:
            flush = getattr(self.stream, "flush", None)
            if flush is not None:
                flush()
        finally:
            self.release()

    def handleError(self, record: logging.LogRecord) -> None:
        _report_failure()


# How long the database's log row is waited for inside brief_writes().
BRIEF_WRITE_SECONDS: Final = 0.5


class _Brief(threading.local):
    on = False


_BRIEF: Final = _Brief()


@contextlib.contextmanager
def brief_writes() -> Iterator[None]:
    """While inside, this thread writes each log row to the database for work a stop waits for:
    it waits :data:`BRIEF_WRITE_SECONDS` for a thread that is writing a row, and as long for a
    busy database. A row it cannot write is on the console only."""
    was, _BRIEF.on = _BRIEF.on, True
    try:
        yield
    finally:
        _BRIEF.on = was


class DatabaseLogHandler(_MaskedHandler):
    """Writes each masked record to the shared database's application log."""

    def __init__(self, db: Database, process: str) -> None:
        super().__init__()
        self._db = db
        self._process = process
        self.setFormatter(RedactingFormatter("%(message)s"))

    def _take(self) -> bool:
        if not _BRIEF.on:
            return super()._take()
        assert self.lock is not None  # noqa: S101 - logging.Handler makes it
        return self.lock.acquire(timeout=BRIEF_WRITE_SECONDS)

    def handle(self, record: logging.LogRecord) -> bool:
        """As :meth:`logging.Handler.handle`, which waits for the lock without end."""
        kept = self.filter(record)
        if isinstance(kept, logging.LogRecord):
            record = kept
        if kept and self._take():
            try:
                self.emit(record)
            finally:
                self.release()
        return bool(kept)

    def _write(self, line: str, record: logging.LogRecord) -> None:
        self._db.add_log(
            time=record.created,
            level=record.levelname.lower(),
            logger=record.name,
            process=self._process,
            message=line,
            busy=BRIEF_WRITE_SECONDS if _BRIEF.on else None,
        )

    def handleError(self, record: logging.LogRecord) -> None:
        _report_failure()


class _LastResort(_RedactingStreamHandler):
    """What logging uses where no handler is set yet, which writes a warning to standard error as it
    came: this one masks it (the shapes only: no value is held before the configuration is read)."""

    def __init__(self) -> None:
        super().__init__(sys.stderr)
        self.setLevel(logging.WARNING)
        self.setFormatter(RedactingFormatter("%(levelname)s:%(name)s:%(message)s"))

    @property
    def stream(self) -> TextIO:
        return sys.stderr

    @stream.setter
    def stream(self, value: TextIO) -> None:
        return


def mask_early_records() -> None:
    """Records written before :func:`configure_logging` (the credential file's, the masking
    policy's) are masked too: logging's own last resort writes them as they came."""
    logging.lastResort = _LastResort()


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


# A refusal is logged at most once a minute for each reason: anyone who can reach the port can be
# refused, and every log line is a row written to the shared database (#12).
REFUSAL_LOG_SECONDS: Final = 60.0


class CoalescedLog:
    """Writes a warning at most once per ``seconds`` for each message: a line that anyone who can
    reach the port can cause would otherwise be one database row per request (#12). The lines in
    between are counted, and the next one says how many there were."""

    def __init__(
        self,
        logger: logging.Logger,
        seconds: float,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._logger = logger
        self._seconds = seconds
        self._clock = clock
        self._last: dict[str, tuple[float, int]] = {}

    def __call__(self, message: str) -> bool:
        """Whether the line was written, and not only counted."""
        now = self._clock()
        logged = self._last.get(message)
        if logged is not None and now - logged[0] < self._seconds:
            self._last[message] = (logged[0], logged[1] + 1)
            return False
        more = logged[1] if logged is not None else 0
        if more:
            self._logger.warning("%s (and %d more since the last such line)", message, more)
        else:
            self._logger.warning("%s", message)
        self._last[message] = (now, 0)
        return True
