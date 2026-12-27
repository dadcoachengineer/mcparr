"""MCParr's own log: redacted everywhere; stdio processes never write to standard output."""

import io
import logging
import sys
import threading
from pathlib import Path

import pytest

from mcparr import applog
from mcparr.applog import configure_logging
from mcparr.db import Database
from mcparr.health import Health, Severity
from mcparr.safety import redact


@pytest.fixture
def db(tmp_path: Path) -> Database:
    return Database(tmp_path / "mcparr.db")


def test_records_are_redacted_in_the_database_and_the_console(db: Database) -> None:
    stream = io.StringIO()
    logger = configure_logging(db, process="server", level="info", stdio=False, stream=stream)
    logger.getChild("test").info("calling http://192.0.2.10/api?apikey=%s", "fake-api-key-0000")
    [record] = db.logs_after()
    assert "fake-api-key-0000" not in record.message
    assert "192.0.2.10" not in record.message
    assert (record.level, record.logger, record.process) == ("info", "mcparr.test", "server")
    assert "fake-api-key-0000" not in stream.getvalue()
    assert "apikey=[REDACTED]" in stream.getvalue()


def test_exception_text_is_redacted(db: Database) -> None:
    stream = io.StringIO()
    logger = configure_logging(db, process="server", level="info", stdio=False, stream=stream)
    try:
        raise ValueError("token=fake-token-value at person@example.com")
    except ValueError:
        logger.exception("failed")
    assert "fake-token-value" not in stream.getvalue()
    assert "person@example.com" not in stream.getvalue()
    assert "ValueError" in stream.getvalue()


def test_stdio_process_logs_to_stderr_not_stdout(
    db: Database, capsys: pytest.CaptureFixture[str]
) -> None:
    logger = configure_logging(db, process="stdio-1", level="info", stdio=True)
    logger.warning("hello from stdio")
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "hello from stdio" in captured.err


def test_server_process_logs_to_stdout(db: Database, capsys: pytest.CaptureFixture[str]) -> None:
    logger = configure_logging(db, process="server", level="info", stdio=False)
    logger.info("hello from server")
    assert "hello from server" in capsys.readouterr().out


def test_level_filters_and_reconfiguring_does_not_duplicate(db: Database) -> None:
    stream = io.StringIO()
    configure_logging(db, process="server", level="info", stdio=False, stream=stream)
    logger = configure_logging(db, process="server", level="warning", stdio=False, stream=stream)
    logger.info("dropped")
    logger.warning("kept")
    assert [r.message for r in db.logs_after()] == ["kept"]
    assert stream.getvalue().count("kept") == 1


def test_a_database_failure_does_not_raise(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = Database(tmp_path / "mcparr.db")
    logger = configure_logging(
        db, process="server", level="info", stdio=False, stream=io.StringIO()
    )
    db.path = tmp_path / "gone" / "mcparr.db"
    logging.raiseExceptions = True
    logger.info("still fine")
    assert capsys.readouterr().err == "mcparr: a log record could not be written\n"


def test_health_messages() -> None:
    health = Health()
    health.set("binding:b", Severity.WARNING, "credential not bound")
    health.set("binding:a", Severity.WARNING, "credential not bound")
    health.set("config", Severity.ERROR, "bad")
    assert [m.key for m in health.messages()] == ["binding:a", "binding:b", "config"]
    health.clear_prefix("binding:")
    health.clear("missing")
    assert [m.key for m in health.messages()] == ["config"]
    health.clear("config")
    assert health.messages() == []


def test_a_failed_log_call_never_raises_or_leaks(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    db = Database(tmp_path / "mcparr.db")
    logger = configure_logging(
        db, process="server", level="info", stdio=False, stream=io.StringIO()
    )
    db.path = tmp_path / "gone" / "mcparr.db"
    logging.raiseExceptions = True
    logger.info("password=%s", "fake-password-0000")
    logger.info("%d", "not a number")
    err = capsys.readouterr().err
    assert "fake-password-0000" not in err
    lines = err.splitlines()
    assert len(lines) >= 2
    assert set(lines) == {"mcparr: a log record could not be written"}


def test_other_libraries_warnings_are_redacted_on_the_console(db: Database) -> None:
    stream = io.StringIO()
    configure_logging(db, process="server", level="info", stdio=False, stream=stream)
    logging.getLogger("httpx").warning("GET http://192.0.2.10/api?apikey=fake-key-0000")
    logging.getLogger("httpx").info("dropped below warning")
    out = stream.getvalue()
    assert "fake-key-0000" not in out
    assert "192.0.2.10" not in out
    assert "dropped" not in out


def test_a_stdio_process_cannot_log_to_stdout(db: Database) -> None:
    with pytest.raises(ValueError, match="standard output"):
        configure_logging(db, process="stdio-1", level="info", stdio=True, stream=sys.stdout)


def test_a_held_value_hides_text_but_not_the_formats_own_fields(db: Database) -> None:
    # #195: a held value that is also the logger's name is removed from the message and the
    # exception text, and the line keeps its logger name, level and time.
    stream = io.StringIO()
    logger = configure_logging(db, process="server", level="info", stdio=False, stream=stream)
    redact.hold_for_process(redact.HeldSecrets(["fixture-held-name", "ERROR"]))
    child = logger.getChild("fixture-held-name")
    try:
        raise ValueError("refused for fixture-held-name")
    except ValueError:
        child.exception("connected as %s", "fixture-held-name", stack_info=True)
    out = stream.getvalue()
    first = out.splitlines()[0]
    assert " ERROR mcparr.fixture-held-name: connected as [REDACTED]" in first
    assert "refused for [REDACTED]" in out
    assert out.count("fixture-held-name") == 1
    [record] = db.logs_after()
    assert record.logger == "mcparr.fixture-held-name"
    assert record.message.startswith("connected as [REDACTED]")
    assert "refused for [REDACTED]" in record.message


def test_formatting_leaves_the_record_as_it_was(db: Database) -> None:
    # Every handler formats the same record, so redacting for one must not change it for the next.
    seen: list[tuple[object, ...]] = []

    class Spy(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            seen.append((record.msg, record.args, record.exc_text, record.stack_info))

    logger = configure_logging(
        db, process="server", level="info", stdio=False, stream=io.StringIO()
    )
    # This test's own name is in the stack, so redacting the stack changes it.
    here = "test_formatting_leaves_the_record_as_it_was"
    redact.hold_for_process(redact.HeldSecrets(["fixture-held-name", here]))
    logger.addHandler(Spy())
    try:
        raise ValueError("fixture-held-name")
    except ValueError:
        logger.error("as %s", "fixture-held-name", exc_info=True, stack_info=True)
    [(msg, args, exc_text, stack)] = seen
    assert (msg, args, exc_text) == ("as %s", ("fixture-held-name",), None)
    assert isinstance(stack, str)
    assert here in stack


def test_a_logger_named_for_a_credential_keeps_its_first_word(db: Database) -> None:
    # #195: the shape pass no longer reads the logger's name and the message as one text.
    stream = io.StringIO()
    logger = configure_logging(db, process="server", level="info", stdio=False, stream=stream)
    logger.getChild("web.auth").warning("the setup token file is gone")
    assert "mcparr.web.auth: the setup token file is gone" in stream.getvalue()


def test_the_handlers_lock_is_free_after_a_record_and_one_logged_while_it_was_written() -> None:
    log = logging.getLogger("mcparr.test.handler_lock")
    log.propagate = False
    written: list[str] = []

    class Stream:
        def write(self, text: str) -> None:
            written.append(text)
            if len(written) == 1:
                log.warning("while the first is written")

    handler = applog._RedactingStreamHandler(Stream())  # type: ignore[arg-type]
    log.addHandler(handler)
    try:
        log.warning("first")
    finally:
        log.removeHandler(handler)
    assert len(written) == 2
    lock = handler.lock
    assert lock is not None
    free: list[bool] = []

    def take() -> None:
        free.append(lock.acquire(timeout=1))
        if free[0]:
            lock.release()

    other = threading.Thread(target=take)
    other.start()
    other.join(10)
    assert free == [True]
