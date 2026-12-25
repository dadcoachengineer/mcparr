"""Numbered markers through the service (#333, step 4c), the review's findings: the size limit is
measured on what the client gets, and a failure of any one function of the numbering never fails a
call, a reload or a log line (the call answers as it does without numbers).
"""

from __future__ import annotations

import inspect
import json
import logging
import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import markers_service as ms
import mcp_types as types
import pytest

from mcparr.safety import marker_guard, markers
from mcparr.safety.masker import Category, Literal
from mcparr.service import KINDS_LINE_ROOM, MAX_RESULT_BYTES, NUMBERING_HEALTH_KEY

pytestmark = pytest.mark.anyio


def structured_of(result: types.CallToolResult) -> dict[str, Any]:
    assert result.structured_content is not None
    return dict(result.structured_content)


def wire(result: types.CallToolResult) -> int:
    return len(json.dumps(structured_of(result)))


def answer(result: types.CallToolResult) -> int:
    """What the client is given, in characters: the larger of the structured content and the text
    block (which lists each item in its short form and then holds the content again)."""
    return max(wire(result), len(ms.text_of(result)))


# --- the size limit is measured on the form the client gets ------------------------------------


async def test_a_list_that_fits_numbered_is_not_cut_because_its_sentinels_are_longer(
    tmp_path: Path,
) -> None:
    """Over HTTP the result is measured as the client gets it. A result of 4,900 items, one
    address each, is 4,900 x 50 bytes numbered and 4,900 x 57 as the first stage writes it."""
    service = ms.make(tmp_path)
    one = await ms.call(service, ms.Case(texts=["192.0.2.1"]))
    two = await ms.call(service, ms.Case(texts=["192.0.2.1"] * 2))
    each = answer(two) - answer(one)  # the item in the text, in the content, and the separators
    fits = (MAX_RESULT_BYTES - KINDS_LINE_ROOM - 200) // each
    case = ms.Case(texts=["192.0.2.1"] * fits)
    http = await ms.call(service, case, http=True)
    stdio = await ms.call(service, case, http=False)
    assert answer(http) <= MAX_RESULT_BYTES
    assert answer(stdio) <= MAX_RESULT_BYTES
    # The sentinel form of that result is over the limit, and neither client has it cut.
    assert structured_of(http)["truncated"] is False
    assert structured_of(stdio)["truncated"] is False
    assert structured_of(http)["returned"] == fits


async def test_a_list_that_does_not_fit_is_cut_to_the_most_items_that_do_as_the_client_gets_it(
    tmp_path: Path,
) -> None:
    service = ms.make(tmp_path)
    one = await ms.call(service, ms.Case(texts=["192.0.2.1"]))
    two = await ms.call(service, ms.Case(texts=["192.0.2.1"] * 2))
    each = answer(two) - answer(one)
    count = MAX_RESULT_BYTES // each + 50
    http = await ms.call(service, ms.Case(texts=["192.0.2.1"] * count), http=True)
    out = structured_of(http)
    assert out["truncated"] is True
    assert answer(http) + KINDS_LINE_ROOM <= MAX_RESULT_BYTES
    # One item more would not have fitted (the note's own digits may be one character shorter).
    assert answer(http) + KINDS_LINE_ROOM + each + 10 > MAX_RESULT_BYTES


async def test_a_new_value_is_measured_with_the_number_it_will_get(tmp_path: Path) -> None:
    """The second new value of a call gets the next number after the first: 9, then 10, which is
    one character longer. A list of the second value is cut to the most items that fit as the
    client gets them, and is numbered."""
    for name in ("a", "b"):
        (tmp_path / name).mkdir()
    probe = ms.make(tmp_path / "a")
    probe.markers._counters._values["IP"] = 8
    first = await ms.call(probe, ms.Case(texts=["192.0.2.1", "192.0.2.2"]))
    third = await ms.call(probe, ms.Case(texts=["192.0.2.1", "192.0.2.2", "192.0.2.2"]))
    each = answer(third) - answer(first)  # [REDACTED-IP-10]
    service = ms.make(tmp_path / "b")
    service.markers._counters._values["IP"] = 8
    count = (MAX_RESULT_BYTES - KINDS_LINE_ROOM - 120) // each + 50
    result = await ms.call(service, ms.Case(texts=["192.0.2.1"] + ["192.0.2.2"] * count))
    out = structured_of(result)
    assert out["truncated"] is True
    assert out["items"][0].count("[REDACTED-IP-9]") == 1
    assert out["items"][-1].count("[REDACTED-IP-10]") == 1
    assert answer(result) + KINDS_LINE_ROOM <= MAX_RESULT_BYTES
    assert answer(result) + KINDS_LINE_ROOM + each + 10 > MAX_RESULT_BYTES


async def test_a_number_that_is_wider_than_the_table_gave_when_measured_is_never_over_the_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another call may take numbers between the measuring and the end of this call, and a number
    of two digits where one was measured makes each marker longer by one. A result that would then
    be over the limit is returned as it is without numbers, which is never longer."""
    service = ms.make(tmp_path)
    service.markers._counters._values["IP"] = 3
    one = await ms.call(service, ms.Case(texts=["192.0.2.1"]))
    two = await ms.call(service, ms.Case(texts=["192.0.2.1"] * 2))
    each = answer(two) - answer(one)
    fits = (MAX_RESULT_BYTES - KINDS_LINE_ROOM - 400) // each
    tree = markers.Finisher.tree

    def measured(self: markers.Finisher, value: Any) -> Any:
        done = tree(self, value)
        if self._dry and isinstance(value, dict):  # the whole result, not a part of it
            self._call.table._counters._values["IP"] = (
                49  # taken by another call, after the size was measured
            )
        return done

    (tmp_path / "other").mkdir()
    other = ms.make(tmp_path / "other")
    other.markers._counters._values["IP"] = 3
    monkeypatch.setattr(markers.Finisher, "tree", measured)
    result = await ms.call(other, ms.Case(texts=["192.0.2.2"] * fits))
    assert not result.is_error
    assert answer(result) <= MAX_RESULT_BYTES
    assert structured_of(result)["returned"] == fits  # not cut: it fitted as it was measured
    assert markers.SENTINEL.search(json.dumps(structured_of(result)) + ms.text_of(result)) is None


async def test_two_threads_that_fail_together_log_one_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    import contextvars
    import threading

    barrier = threading.Barrier(2)

    def fails() -> str:
        barrier.wait()
        raise RuntimeError("boom 192.0.2.99")

    def one() -> str:
        return marker_guard.attempt("a step", fails, lambda: "plain")

    with caplog.at_level(logging.WARNING), marker_guard.contained(None):
        results: list[str] = []
        contexts = [contextvars.copy_context() for _ in range(2)]
        threads = [
            threading.Thread(target=lambda c=c: results.append(c.run(one))) for c in contexts
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        assert marker_guard.failed()
    assert results == ["plain", "plain"]
    assert [r.levelno for r in caplog.records] == [logging.WARNING]
    assert "192.0.2.99" not in caplog.text


# --- a failure of any one function of the numbering --------------------------------------------

_SKIP = {"__repr__", "__init__", "__class_getitem__"}


def numbering_functions() -> Iterator[tuple[str, object, str, Any]]:
    """Each function and method the module defines: ``(label, owner, name, original)``."""
    for name, fn in inspect.getmembers(markers, inspect.isfunction):
        if fn.__module__ == markers.__name__:
            yield name, markers, name, fn
    for cls in (markers.Entry, markers.Table, markers.Call, markers.Finisher):
        for name, member in vars(cls).items():
            if name in _SKIP:
                continue
            if inspect.isfunction(member) or isinstance(member, property):
                yield f"{cls.__name__}.{name}", cls, name, member


FUNCTIONS = list(numbering_functions())
ERRORS = ["192.0.2.2 refused, and then 192.0.2.1 did, said [REDACTED-USER-79]"]
# The last text of each call is written by a service like a numbered marker: it must read as text.
SHAPES = [
    "192.0.2.1 up",
    "mail bob@example.com",
    "user ALICE",
    "nas.example at 192.0.2.1:80",
    "seen [REDACTED-IP-77] and [redacted-host-78]",
]
DECLARED = [Literal("alice", Category.USER_NAME), Literal("nas.example", Category.ADDRESS)]


def scenario() -> list[ms.Case]:
    return [
        ms.Case(texts=SHAPES, declared=DECLARED, note="and 192.0.2.3"),
        ms.Case(error=ERRORS[0]),
        ms.Case(
            texts=[" ".join(f"198.51.100.{n}" for n in range(1, 30)) + " [REDACTED-EMAIL-80]"],
            max_length=2000,
        ),
    ]


def snapshot(result: types.CallToolResult) -> str:
    return json.dumps(result.structured_content) + "|" + ms.text_of(result)


FORGED = re.compile(r"\[(REDACTED-(?:IP|EMAIL|HOST|USER)-[0-9]+)\]", re.IGNORECASE)


def as_text(shown: str) -> str:
    """What a call over HTTP without numbers answers: the answer over stdio, where a run that a
    service wrote like a numbered marker reads as text."""
    return FORGED.sub(r"(\1)", shown)


async def run_case(
    folder: Path, case: ms.Case, *, http: bool, reload: bool = False
) -> tuple[str, list[logging.LogRecord]]:
    """One case of the scenario on a service of its own (the numbers are the process's, so each
    case starts from an empty table), after a reload of what is held if asked; what it answers
    and the warnings the reload and the call logged."""
    folder.mkdir()
    service = ms.make(folder)
    handler = Records()
    logging.getLogger().addHandler(handler)
    try:
        if reload:
            service.hold_tested("main", ["fake-held-value-0000"])
            service.use(ms.load(folder, key="fake-key-0000"))
        result = await ms.call(service, case, http=http)
    finally:
        logging.getLogger().removeHandler(handler)
    return snapshot(result), [r for r in handler.records if r.levelno >= logging.WARNING]


class Records(logging.Handler):
    def __init__(self) -> None:
        super().__init__(logging.DEBUG)
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord) -> None:
        self.records.append(record)


def broken(label: str) -> Callable[..., Any]:
    def boom(*args: object, **kwargs: object) -> Any:
        raise RuntimeError(f"{label} failed on 192.0.2.99")

    return boom


@pytest.mark.parametrize("label", [f[0] for f in FUNCTIONS])
async def test_with_any_one_function_of_the_numbering_raising_the_call_answers_without_numbers(
    label: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The numbering is on, and one function of it raises, at a reload and in each of three
    calls (texts, an error, a text with 29 addresses). Each call answers as it does without
    numbers, or, where it never reaches the function, as it does with them; no sentinel is in an
    answer, no exception text is, and a call logs at most one warning."""
    cases = scenario()
    numbered = [(await run_case(tmp_path / f"n{i}", c, http=True))[0] for i, c in enumerate(cases)]
    plain = [
        as_text((await run_case(tmp_path / f"p{i}", c, http=False))[0]) for i, c in enumerate(cases)
    ]
    [(_, owner, name, original)] = [f for f in FUNCTIONS if f[0] == label]
    monkeypatch.setattr(
        owner, name, property(broken(label)) if isinstance(original, property) else broken(label)
    )
    for i, case in enumerate(cases):
        for reload in (False, True):
            got, warnings = await run_case(
                tmp_path / f"t{i}{reload}", case, http=True, reload=reload
            )
            assert "internal error" not in got
            assert markers.SENTINEL.search(got) is None
            assert "failed on" not in got
            assert not re.search(r"\[REDACTED-(IP|EMAIL|HOST|USER)-(77|78|79|80)\]", got, re.I)
            assert len(warnings) <= (2 if reload else 1), [w.getMessage() for w in warnings]
            assert all("192.0.2.99" not in w.getMessage() for w in warnings)
            assert got in (numbered[i], plain[i]), (label, i, reload, got)


# --- numbers off, and back -----------------------------------------------------------------------


async def test_a_reload_that_cannot_clear_the_table_stops_numbers_says_so_and_tries_again(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    service = ms.make(tmp_path)
    case = ms.Case(texts=["192.0.2.1 and [REDACTED-IP-77]"])
    hidden = ms.Case(texts=["192.0.2.1 and [REDACTED\u200b-HOST-5]"])
    first = snapshot(await ms.call(service, case))
    assert "[REDACTED-IP-1]" in first
    drop = markers.Table.drop_equal
    monkeypatch.setattr(markers.Table, "drop_equal", lambda *a: (_ for _ in ()).throw(KeyError()))
    with caplog.at_level(logging.WARNING):
        service.use(ms.load(tmp_path, key="fake-key-0000"))
    assert [m.key for m in service._health.messages()].count(NUMBERING_HEALTH_KEY) == 1
    [message] = [m for m in service._health.messages() if m.key == NUMBERING_HEALTH_KEY]
    assert "restart" in message.message
    off = snapshot(await ms.call(service, case))
    # No number, and a run a service wrote like one reads as text, also with an invisible letter.
    assert markers.MARKER.search(off) is None
    assert markers.SENTINEL.search(off) is None
    assert "(REDACTED-IP-77)" in off
    assert "[REDACTED-IP-77]" not in off
    invisible = snapshot(await ms.call(service, hidden))
    assert "[REDACTED-HOST-5]" not in invisible
    assert "(REDACTED-HOST-5)" in invisible
    old = service.markers
    monkeypatch.setattr(markers.Table, "drop_equal", drop)
    service.use(ms.load(tmp_path, key="fake-key-0000"))
    assert NUMBERING_HEALTH_KEY not in [m.key for m in service._health.messages()]
    assert service.markers is not old
    back = snapshot(await ms.call(service, case))
    # A new table goes on from the numbers given: the value is new to it, and 1 is not given again.
    assert "[REDACTED-IP-2]" in back
    assert "[REDACTED-IP-1]" not in back


def test_the_map_keys_of_a_result_without_numbers_are_read_as_text_too() -> None:
    out = marker_guard.plain_markers(
        {
            "[REDACTED-IP~12345678]": ["[REDACTED-USER^01234567]"],
            "[REDACTED-IP-9]": "[redacted-ip-9]",
        }
    )
    assert out == {"[REDACTED-IP]": ["[REDACTED]"], "(REDACTED-IP-9)": "(redacted-ip-9)"}


def test_a_reload_within_a_call_whose_numbering_failed_still_cleans_the_table(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    # A reload can run in the context of a call, whose failure is that call's own: the table is
    # cleaned all the same, and the process goes on with its numbers.
    service = ms.make(tmp_path)
    cleaned: list[object] = []
    monkeypatch.setattr(service.markers, "drop_equal", cleaned.append)

    def boom() -> str:
        raise RuntimeError("fake")

    with caplog.at_level(logging.WARNING), marker_guard.contained(None):
        assert marker_guard.attempt("a step", boom, lambda: "plain") == "plain"
        assert marker_guard.failed()
        service._hold_for_log()
    assert len(cleaned) == 1
    assert not service._numbering_off
    # And the other way round: what fails in the reload is no failure of the call.
    monkeypatch.setattr(service.markers, "drop_equal", lambda _held: boom())
    with marker_guard.contained(None):
        service._hold_for_log()
        assert not marker_guard.failed()
    assert service._numbering_off
