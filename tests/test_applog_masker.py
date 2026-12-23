"""MCParr's own log goes through the shared masker (#333, step 3, PR 6).

What is held for a record: the call's values inside a tool call, and the process's own outside
one. The records go to the console and to the database, which the log page and the export read.
Every kind of value is masked there, whatever a service's settings show, and nothing is numbered.
The yardstick for the unchanged lines is the redactor at edff057 (``data/log_main_edff057.json``).
"""

from __future__ import annotations

import gc
import inspect
import io
import json
import logging
import sys
import threading
import weakref
from pathlib import Path
from typing import Any

import pytest
from held_log import redact_for_log

from mcparr import applog
from mcparr.applog import configure_logging
from mcparr.db import Database
from mcparr.safety import markers, redact
from mcparr.safety import masker as masker_module
from mcparr.safety.masker import mask_for_log
from mcparr.safety.redact import HeldSecrets, holding

KEY = "fk-apikey-8Qw2LmZp7XtR4vWc"
OLD_KEY = "radarr-api-ABC123def456GHI789"
PASSWORD = "S3cr3t&P@ss/word+=2024!"
# No shape masks it: only a held set does.
PLAIN = "okapi-lantern-bluebird"


class Site:
    def __init__(self, db: Database, stream: io.StringIO, logger: logging.Logger) -> None:
        self.db, self.stream, self.logger = db, stream, logger

    def rows(self) -> list[str]:
        return [r.message for r in self.db.logs_after(0, 10_000)]


@pytest.fixture
def site(tmp_path: Path) -> Site:
    db = Database(tmp_path / "mcparr.db")
    stream = io.StringIO()
    logger = configure_logging(db, process="server", level="info", stdio=False, stream=stream)
    return Site(db, stream, logger.getChild("probe"))


def _hold(*values: str, user_names: tuple[str, ...] = ()) -> HeldSecrets:
    held = HeldSecrets([*values, *user_names], watch=user_names, user_names=user_names)
    redact.hold_for_process(held)
    return held


# --- 1: who writes -----------------------------------------------------------------------------


def test_a_held_value_is_masked_in_the_console_and_in_the_row_outside_a_tool_call(
    site: Site,
) -> None:
    _hold(KEY)
    site.logger.warning("GET http://192.0.2.10/api?apikey=%s -> 401", KEY)
    [row] = site.rows()
    assert KEY not in row
    assert "192.0.2.10" not in row
    assert KEY not in site.stream.getvalue()
    assert "WARNING mcparr.probe: GET http://[REDACTED-IP]/api?apikey=[REDACTED] -> 401" in (
        site.stream.getvalue()
    )


@pytest.mark.parametrize(
    "written",
    [
        KEY,
        KEY.upper(),
        "fk&#45;apikey&#45;8Qw2LmZp7XtR4vWc",
        "fk%2Dapikey%2D8Qw2LmZp7XtR4vWc",
        "fk-apikey-8Qw2\u200bLmZp7XtR4vWc",
        "fk-apikey-8Qw2LmZp7XtR4vWc".replace("-", "\\u002d"),
    ],
)
def test_a_held_value_is_masked_in_each_written_form(site: Site, written: str) -> None:
    _hold(KEY)
    site.logger.error("refused: %s", written)
    assert [row for row in site.rows() if "8Qw2" in row] == []
    assert "8Qw2" not in site.stream.getvalue()


def test_a_record_of_a_library_goes_through_the_same_masker(site: Site) -> None:
    _hold(KEY)
    logging.getLogger("httpx").warning("HTTP Request: GET https://203.0.113.4/?token=%s", KEY)
    assert KEY not in site.stream.getvalue()
    assert "[REDACTED-IP]" in site.stream.getvalue()


def test_an_exception_keeps_its_line_breaks_and_masks_its_cause_and_context(
    site: Site,
) -> None:
    _hold(KEY, OLD_KEY)
    try:
        try:
            raise OSError(f"connect to 192.0.2.7 with {OLD_KEY} failed")
        except OSError as cause:
            raise ValueError(f"login as {KEY}") from cause
    except ValueError:
        site.logger.exception("task failed")
    [row] = site.rows()
    assert KEY not in row
    assert OLD_KEY not in row
    assert "192.0.2.7" not in row
    assert row.startswith("task failed\nTraceback (most recent call last):\n")
    assert "\nOSError: connect to [REDACTED-IP] with [REDACTED] failed\n" in row
    assert "direct cause of the following exception" in row
    assert row.endswith("ValueError: login as [REDACTED]")
    assert row.count("\n") > 5
    assert row == site.stream.getvalue().split(" mcparr.probe: ", 1)[1].rstrip("\n")


def test_a_stack_is_masked_too(site: Site) -> None:
    here = "test_a_stack_is_masked_too"
    _hold(here)
    site.logger.error("where", stack_info=True)
    assert here not in site.stream.getvalue()
    assert "Stack (most recent call last):" in site.stream.getvalue()


class _Secret:
    def __str__(self) -> str:
        return f"secret({KEY})"


def test_arguments_that_are_not_text_are_masked_after_they_are_written(site: Site) -> None:
    _hold(KEY)
    site.logger.info("%s %d %r", _Secret(), 5, [KEY])
    site.logger.info("%(a)s and %(b)s", {"a": _Secret(), "b": 2})
    assert KEY not in site.stream.getvalue()
    rows = site.rows()
    assert rows[0] == "secret([REDACTED]) 5 ['[REDACTED]']"
    assert rows[1] == "secret([REDACTED]) and 2"


def test_a_record_that_cannot_be_formatted_is_written_and_says_so(site: Site) -> None:
    record = logging.LogRecord(
        "mcparr.probe", logging.WARNING, __file__, 1, "count %d", ("x",), None
    )
    for handler in logging.getLogger("mcparr").handlers:
        if isinstance(handler, applog._MaskedHandler):  # not pytest's, which would raise
            handler.handle(record)
    [row] = site.rows()
    assert row == "[log message could not be formatted: TypeError]"
    assert "could not be formatted: TypeError" in site.stream.getvalue()


def test_a_record_written_before_any_value_is_held_has_its_shapes_masked(site: Site) -> None:
    redact._PROCESS_HELD = None
    site.logger.warning("calling http://192.0.2.10/?apikey=abcdef123456 as person@example.com")
    [row] = site.rows()
    assert row == "calling http://[REDACTED-IP]/?apikey=[REDACTED] as [REDACTED-EMAIL]"


def test_the_last_resort_masks_what_is_written_before_logging_is_set_up(
    capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(logging, "lastResort", logging.lastResort)
    applog.mask_early_records()
    handler = logging.lastResort
    assert handler is not None
    record = logging.LogRecord(
        "mcparr.credentials", logging.WARNING, __file__, 1, "key %s at %s", (KEY, "192.0.2.9"), None
    )
    redact.hold_for_process(HeldSecrets([KEY]))
    handler.handle(record)
    err = capsys.readouterr().err
    assert err == "WARNING:mcparr.credentials:key [REDACTED] at [REDACTED-IP]\n"
    assert handler.level == logging.WARNING


# --- 2: which values are held ------------------------------------------------------------------


def test_a_tool_calls_values_are_the_ones_held_inside_it(site: Site) -> None:
    redact.hold_for_process(HeldSecrets(()))
    with holding(HeldSecrets([PLAIN])):
        site.logger.warning("inside %s", PLAIN)
    site.logger.warning("outside %s", PLAIN)
    inside, outside = site.rows()
    assert inside == "inside [REDACTED]"
    assert outside == f"outside {PLAIN}"  # nothing is held outside a call and for the process


def test_a_changed_credential_stays_hidden_as_long_as_the_process_holds_it(site: Site) -> None:
    _hold(OLD_KEY)
    site.logger.info("1 %s", OLD_KEY)
    # A reload: the new set holds both (a changed value is held for a while), then only the new.
    _hold(OLD_KEY, KEY)
    site.logger.info("2 %s %s", OLD_KEY, KEY)
    _hold(KEY)
    site.logger.info("3 %s %s", OLD_KEY, KEY)
    one, two, three = site.rows()
    assert one == "1 [REDACTED]"
    assert two == "2 [REDACTED] [REDACTED]"
    assert three == f"3 {OLD_KEY} [REDACTED]"


def test_the_masker_made_for_a_held_set_goes_with_it() -> None:
    held = _hold(PLAIN)
    assert mask_for_log(f"x {PLAIN}") == "x [REDACTED]"
    masker = masker_module.held_masker(held)
    ref = weakref.ref(masker)
    del masker
    redact.hold_for_process(HeldSecrets(()))
    del held
    gc.collect()
    assert ref() is None
    assert mask_for_log(f"x {PLAIN}") == f"x {PLAIN}"


# --- 3: where the records go -------------------------------------------------------------------


def test_the_log_masks_every_kind_and_numbers_none_inside_a_numbered_call(site: Site) -> None:
    held = HeldSecrets(["jsmith-admin", KEY], watch=["jsmith-admin"], user_names=["jsmith-admin"])
    redact.hold_for_process(held)
    with markers.numbering(markers.Table()):
        site.logger.warning(
            "user jsmith-admin at 192.0.2.5 and person@example.com with %s from host.example.net",
            KEY,
        )
    [row] = site.rows()
    assert "~" not in row
    for shown in ("jsmith-admin", "192.0.2.5", "person@example.com", KEY):
        assert shown not in row
    assert row.count("[REDACTED") >= 4


def test_the_log_function_takes_no_setting() -> None:
    assert list(inspect.signature(mask_for_log).parameters) == ["text"]


def test_the_row_the_page_and_the_export_read_is_the_masked_one(site: Site) -> None:
    from mcparr.logexport.format import app_entry

    _hold(KEY)
    site.logger.error("failed with %s", KEY)
    [record] = site.db.logs_after(0)
    assert app_entry(record).message == "failed with [REDACTED]"


# --- 4: the time -------------------------------------------------------------------------------


def test_the_two_handlers_share_one_masking_of_a_record(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls: list[str] = []
    real = mask_for_log

    def counting(text: str) -> str:
        calls.append(text)
        return real(text)

    monkeypatch.setattr("mcparr.applog.mask_for_log", counting)
    site.logger.info("one record, two handlers")
    assert calls == ["one record, two handlers"]
    assert len(site.rows()) == 1


def test_a_record_is_cut_at_the_log_limit_never_through_a_marker(site: Site) -> None:
    _hold(KEY)
    # The key stands across the limit: its marker (``[REDACTED]``, 10 characters) would end at
    # 65,540, so the record ends before it, once, with the notice of the cut.
    text = "a " * 32765 + KEY + " b" * 20000
    site.logger.error("%s", text)
    [row] = site.rows()
    assert row == "a " * 32765 + "…[truncated]"
    # The same where a shape's marker is split by the limit: 4,681 whole ``[REDACTED-IP] ``.
    assert mask_for_log("1.2.3.4 " * 20000) == "[REDACTED-IP] " * 4681 + "…[truncated]"


def test_a_burst_of_records_is_written_in_order_and_each_once(site: Site) -> None:
    _hold(KEY)
    for number in range(300):
        site.logger.info("record %d %s", number, KEY)
    rows = site.rows()
    assert rows == [f"record {n} [REDACTED]" for n in range(300)]
    assert site.stream.getvalue().count("record ") == 300


# --- 5: recursion and failure ------------------------------------------------------------------


def test_a_masker_that_fails_writes_the_record_whole_never_as_it_came(
    site: Site, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def broken(text: str) -> str:
        raise RuntimeError(f"cannot mask {text}")

    monkeypatch.setattr("mcparr.applog.mask_for_log", broken)
    monkeypatch.setattr(applog, "_MASK_FAILED", [])
    logging.raiseExceptions = True
    _hold(KEY)
    try:
        raise ValueError(f"bad {KEY}")
    except ValueError:
        site.logger.error("oops %s", KEY, exc_info=True)
    [row] = site.rows()
    assert row == "[REDACTED]\n[REDACTED]"
    assert KEY not in site.stream.getvalue()
    assert " ERROR mcparr.probe: [REDACTED]\n[REDACTED]" in site.stream.getvalue()
    err = capsys.readouterr().err
    assert err.count("masked whole because masking it failed (RuntimeError)") == 1
    assert KEY not in err


def test_a_masker_that_logs_does_not_recurse_and_no_record_is_lost_or_unmasked(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    _hold(KEY)
    real = mask_for_log
    inner = logging.getLogger("mcparr.masker")
    seen = {"depth": 0, "max": 0}

    def noisy(text: str) -> str:
        seen["depth"] += 1
        seen["max"] = max(seen["max"], seen["depth"])
        try:
            if text.startswith("outer"):
                inner.warning("masking one: %s", KEY)
                inner.warning("masking two: %s", KEY)
            return real(text)
        finally:
            seen["depth"] -= 1

    monkeypatch.setattr("mcparr.applog.mask_for_log", noisy)
    site.logger.warning("outer %s", KEY)
    assert seen["max"] == 1  # the record the masker logged waited for the outer one
    rows = site.rows()
    assert sorted(rows) == [
        "masking one: [REDACTED]",
        "masking two: [REDACTED]",
        "outer [REDACTED]",
    ]
    # In the order logged: the record that waited for the one being written, first come first.
    wanted = ["outer [REDACTED]", "masking one: [REDACTED]", "masking two: [REDACTED]"]
    console = site.stream.getvalue().splitlines()
    assert [line.split(": ", 1)[1] for line in console] == wanted
    assert [row for row in rows if row.startswith("masking")] == wanted[1:]
    assert KEY not in site.stream.getvalue()


def test_a_masker_that_logs_for_every_record_ends_and_drops_nothing_unmasked(
    site: Site, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _hold(KEY)
    real = mask_for_log
    inner = logging.getLogger("mcparr.masker")

    def endless(text: str) -> str:
        inner.warning("again %s", KEY)
        return real(text)

    monkeypatch.setattr("mcparr.applog.mask_for_log", endless)
    monkeypatch.setattr(applog, "_DROPPED", [])
    logging.raiseExceptions = True
    site.logger.warning("start %s", KEY)
    assert KEY not in site.stream.getvalue()
    assert len(site.rows()) == applog.MAX_ROUNDS + 1
    assert "dropped: logging it was caused by logging" in capsys.readouterr().err


def test_a_database_that_fails_does_not_lose_the_console_copy(
    site: Site, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    def refuse(**_: Any) -> None:
        raise OSError("disk full")

    monkeypatch.setattr(site.db, "add_log", refuse)
    logging.raiseExceptions = True
    site.logger.warning("still written")
    assert "still written" in site.stream.getvalue()
    assert "could not be written" in capsys.readouterr().err


# --- 6: line breaks ----------------------------------------------------------------------------


@pytest.mark.parametrize("separator", ["\n", "\r\n", "\n    ", "\t", " ", "\u2028", "\x0b"])
def test_a_value_split_by_white_space_is_left_as_main_leaves_it(separator: str) -> None:
    # edff057 finds none of these: white space splits a value for it too, so the text is as it was.
    _hold(KEY)
    text = f"error: {KEY[:10]}{separator}{KEY[10:]} done"
    assert mask_for_log(text) == text


@pytest.mark.parametrize("separator", ["\x00", "\u200b", "\x1b"])
def test_a_value_split_by_a_character_a_fence_removes_is_masked(separator: str) -> None:
    _hold(KEY)
    assert mask_for_log(f"error: {KEY[:10]}{separator}{KEY[10:]} done") == "error: [REDACTED] done"


def test_line_breaks_are_kept() -> None:
    _hold(KEY)
    text = f'Traceback (most recent call last):\n  File "/app/x.py", line 3\n    raise V("{KEY}")\n'
    assert mask_for_log(text) == text.replace(KEY, "[REDACTED]")


# --- the redactor's own answer is the floor ----------------------------------------------------


def test_nothing_shows_that_the_redactor_with_its_last_step_hides() -> None:
    # The step hides ``hun#`` here (``name:[REDACTED]``), where the masker's marker, which takes in
    # the held value and the address after it, stands after the ``#``.
    _hold("hunter2x")
    text = (
        'mysql -h user:hunter2x@[2001:db8::1%br-lan]"svc-ab:hun#ter2x@198.51.100.7'
        "user:hunter2x@2001:db8:a::b:cabc-def -u root"
    )
    assert "hun#" not in mask_for_log(text)
    assert "hun#" not in redact_for_log(text)


@pytest.mark.parametrize(
    "text",
    [
        "Fake%2526Key%253C1%253E@nas.example.net/x",
        "caf%25C3%25A9-pass@nas.example.net/x",
        "log: ab1cd\\u0026ef2gh@[2001:db8::1]:80",
    ],
)
def test_a_record_main_s_error_bound_hid_whole_is_written_as_main_s_log_wrote_it(text: str) -> None:
    # The fallback that hides a whole error, label or Activity entry is not the log's: main's log
    # gave the redactor's text under the held values, never the marker alone, and so does this.
    _hold("Fake&Key<1>", "caf\u00e9-pass", "ab1cd&ef2gh")
    assert redact_for_log(text) != "[REDACTED]"
    assert mask_for_log(text) == redact_for_log(text)


# --- the lines of main -------------------------------------------------------------------------

_SNAPSHOT: dict[str, Any] = json.loads(
    (Path(__file__).parent / "safety" / "data" / "log_main_edff057.json").read_text()
)


@pytest.fixture
def held_configs() -> dict[str, HeldSecrets | None]:
    held: dict[str, HeldSecrets | None] = {}
    for name, cfg in _SNAPSHOT["configs"].items():
        held[name] = (
            HeldSecrets(cfg["values"], watch=cfg["user_names"], user_names=cfg["user_names"])
            if cfg["values"]
            else None
        )
    return held


def test_the_lines_the_log_wrote_before_are_written_as_before_but_for_one_kind(
    held_configs: dict[str, HeldSecrets | None],
) -> None:
    rows = _SNAPSHOT["rows"]
    assert len(rows) >= 400
    assert {row["held"] for row in rows} == {"none", "typical", "user_names"}
    changed = []
    for row in rows:
        redact._PROCESS_HELD = held_configs[row["held"]]
        masked = mask_for_log(row["text"])
        if masked != row["before"]:
            changed.append((row["held"], row["text"], masked))
    # What changes is a held key that the redactor leaves where an HTML decimal reference writes it
    # (``fk&#45;apikey``): the masker hides it, and nothing else on the line.
    assert 20 <= len(changed) < 60
    assert {held for held, _, _ in changed} <= {"typical", "user_names"}
    for _, text, masked in changed:
        assert "&#" in text
        assert "[REDACTED]" in masked
        assert "&#45;" not in masked


def test_nothing_held_changes_no_line() -> None:
    redact._PROCESS_HELD = None
    rows = [row for row in _SNAPSHOT["rows"] if row["held"] == "none"]
    assert len(rows) >= 100
    assert [row["text"] for row in rows if mask_for_log(row["text"]) != row["before"]] == []


def test_no_line_shows_what_main_hid(held_configs: dict[str, HeldSecrets | None]) -> None:
    from mcparr.safety.masker import _not_in, hidden

    checked = 0
    for row in _SNAPSHOT["rows"]:
        redact._PROCESS_HELD = held_configs[row["held"]]
        text, now, main = row["text"], mask_for_log(row["text"]), row["main"]
        if now == main:
            continue
        shown_now, shown_main = hidden(text, now), hidden(text, main)
        assert shown_now is not None
        assert shown_main is not None
        checked += 1
        lost = [
            r for r in _not_in(sorted(shown_main), sorted(shown_now)) if text[r[0] : r[1]].strip()
        ]
        assert lost == [], (text, now, main)
    assert checked > 20


def test_an_exception_that_cannot_be_formatted_is_written_and_says_so(
    site: Site, monkeypatch: pytest.MonkeyPatch
) -> None:
    def refuse(self: logging.Formatter, exc_info: Any) -> str:
        raise RuntimeError("no traceback")

    monkeypatch.setattr(logging.Formatter, "formatException", refuse)
    try:
        raise ValueError("bad")
    except ValueError:
        info = sys.exc_info()
    record = logging.LogRecord("mcparr.probe", logging.ERROR, __file__, 1, "task failed", (), info)
    for handler in logging.getLogger("mcparr").handlers:
        if isinstance(handler, applog._MaskedHandler):  # not pytest's, which would raise
            handler.handle(record)
    [row] = site.rows()
    assert row == "task failed\n[exception could not be formatted: RuntimeError]"


def test_the_last_resort_follows_standard_error_as_it_is_now(
    capsys: pytest.CaptureFixture[str],
) -> None:
    handler = applog._LastResort()
    handler.stream = io.StringIO()  # ignored: it writes where standard error is when it writes
    record = logging.LogRecord("x", logging.WARNING, __file__, 1, "late", (), None)
    handler.handle(record)
    assert capsys.readouterr().err == "WARNING:x:late\n"


def test_each_record_has_its_own_masked_text_and_a_changed_record_is_masked_again(
    site: Site,
) -> None:
    site.logger.info("first %s", PLAIN)
    site.logger.info("second")
    assert site.rows() == [f"first {PLAIN}", "second"]
    assert [line.split(": ", 1)[1] for line in site.stream.getvalue().splitlines()] == [
        f"first {PLAIN}",
        "second",
    ]
    # A handler that changes the record between two others is read again, not remembered.
    _hold(PLAIN)
    record = logging.LogRecord("mcparr.probe", logging.INFO, __file__, 1, "one %s", (PLAIN,), None)
    formatter = applog.RedactingFormatter("%(message)s")
    assert formatter.format(record) == "one [REDACTED]"
    record.msg = "two %s"
    assert formatter.format(record) == "two [REDACTED]"


def test_the_lock_of_the_held_maskers_can_be_taken_again_by_the_thread_that_holds_it() -> None:
    # A signal handler runs on the thread that was building a masker, and logs: it asks for the
    # lock that thread holds. A lock that is not reentrant would never give it.
    done = threading.Event()

    def run() -> None:
        with masker_module._HELD_ONLY_LOCK:
            masker_module.held_masker(HeldSecrets([PLAIN]))
        done.set()

    thread = threading.Thread(target=run, daemon=True)
    thread.start()
    assert done.wait(10)


@pytest.mark.anyio
@pytest.mark.parametrize("entry", ["http", "stdio", "admin"])
async def test_records_before_the_settings_are_read_are_masked_in_every_way_to_start(
    entry: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcparr import cli

    seen: list[object] = []

    class Stop(Exception):
        pass

    def load(*_: object, **__: object) -> object:
        seen.append(logging.lastResort)
        raise Stop

    monkeypatch.setattr(cli, "_load", load)
    monkeypatch.setattr(logging, "lastResort", logging.lastResort)

    async def start() -> None:
        if entry == "admin":
            cli.create_admin_command(tmp_path, {}, {}, "admin", lambda _: "x")
        elif entry == "stdio":
            await cli.serve_stdio(tmp_path, kinds={}, env={})
        else:
            await cli.serve_http(tmp_path, kinds={}, env={})

    with pytest.raises(Stop):
        await start()
    assert isinstance(seen[0], applog._LastResort)
