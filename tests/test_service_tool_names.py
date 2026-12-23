"""The name of a tool that MCParr has is MCParr's own constant (#409): recorded and shown as it is
in Activity, in its filter's list, and at the front of an error, also when a held password is a
word in it (``fakenum`` here, as ``plex`` is in ``plex_libraries``). A name that a client sent and
that is no tool of MCParr's is the client's text, masked as before, also when it only begins with
a tool's name."""

from __future__ import annotations

import logging
from pathlib import Path

import markers_service as ms
import pytest

from mcparr import service as service_module
from mcparr.applog import RedactingFormatter
from mcparr.safety.redact import HeldSecrets, hold_for_process
from mcparr.service import McpService

pytestmark = pytest.mark.anyio

TOOL = "fakenum_read"


def make(tmp_path: Path, key: str = "fakenum", **kwargs: object) -> McpService:
    return ms.make(tmp_path, key=key, **kwargs)  # type: ignore[arg-type]


async def test_activity_records_the_name_of_a_tool_as_it_is(tmp_path: Path) -> None:
    service = make(tmp_path)
    await ms.call(service, ms.Case(texts=["up"]))
    [row] = service._db.recent_activity()
    assert row.tool == TOOL
    assert service._db.activity_values()["tool"] == [TOOL]


async def test_a_name_that_is_no_tool_is_masked_in_activity_as_before(tmp_path: Path) -> None:
    service = make(tmp_path)
    result = await ms.call(service, ms.Case(), name="fakenum_other")
    assert result.is_error
    assert "fakenum" not in ms.text_of(result)
    [row] = service._db.recent_activity()
    assert row.tool == "[REDACTED]_other"
    assert row.outcome == "refused"


async def test_a_name_that_only_begins_with_a_tool_is_masked(tmp_path: Path) -> None:
    service = make(tmp_path)
    await ms.call(service, ms.Case(), name=f"{TOOL}_extra")
    await ms.call(service, ms.Case(), name=f"{TOOL} ")
    rows = service._db.recent_activity()
    assert [r.tool for r in rows] == ["[REDACTED]_read", "[REDACTED]_read_extra"]


async def test_a_tool_that_is_not_offered_keeps_its_name_in_activity_and_in_the_refusal(
    tmp_path: Path,
) -> None:
    service = make(tmp_path, off=[TOOL])
    result = await ms.call(service, ms.Case())
    assert ms.text_of(result) == f"no tool named '{TOOL}' is offered"
    [row] = service._db.recent_activity()
    assert (row.tool, row.outcome) == (TOOL, "refused")


async def test_the_front_of_an_error_keeps_the_name_and_the_rest_is_masked(
    tmp_path: Path,
) -> None:
    service = make(tmp_path)
    result = await ms.call(service, ms.Case(error="no fakenum here at 192.0.2.5"))
    assert result.is_error
    assert ms.text_of(result) == f"{TOOL}: no [REDACTED] here at [REDACTED-IP-1]"
    [row] = service._db.recent_activity()
    assert (row.tool, row.outcome) == (TOOL, "error")


async def test_an_invalid_call_keeps_the_name_at_the_front(tmp_path: Path) -> None:
    service = make(tmp_path)
    result = await ms.call(service, ms.Case(), arguments={"limit": "many"})
    assert ms.text_of(result).startswith(f"{TOOL}: invalid arguments: ")
    [row] = service._db.recent_activity()
    assert (row.tool, row.outcome) == (TOOL, "invalid")


async def test_an_error_the_masker_hides_whole_keeps_the_name_and_the_cause(
    tmp_path: Path,
) -> None:
    service = make(tmp_path, key="hunter2x")
    result = await ms.call(service, ms.Case(error="hunter2x"))
    assert ms.text_of(result) == f"{TOOL}: [REDACTED]"


async def test_a_held_value_across_the_edge_of_the_name_hides_the_name_too(
    tmp_path: Path,
) -> None:
    service = make(tmp_path, key="read: boom")
    result = await ms.call(service, ms.Case(error="boom"))
    shown = ms.text_of(result)
    assert "boom" not in shown
    assert "read: " not in shown
    [row] = service._db.recent_activity()
    assert row.tool == TOOL  # the name in Activity is a constant, whatever the message did


async def test_the_application_log_still_masks_a_held_word_in_a_tool_name(
    caplog: pytest.LogCaptureFixture,
) -> None:
    hold_for_process(HeldSecrets(["fakenum"]))
    try:
        record = logging.LogRecord(
            "mcparr.service", logging.ERROR, "x", 1, "%s failed", (TOOL,), None
        )
        assert RedactingFormatter("%(message)s").format(record) == "[REDACTED]_read failed"
    finally:
        hold_for_process(HeldSecrets([]))


async def test_a_held_value_that_begins_at_the_colon_is_found_in_the_error(
    tmp_path: Path,
) -> None:
    service = make(tmp_path, key=": boom")
    result = await ms.call(service, ms.Case(error="boom"))
    assert "boom" not in ms.text_of(result)
    assert ms.text_of(result).startswith(TOOL)


def test_an_error_hidden_whole_keeps_the_cause_that_mcparr_wrote() -> None:
    held = HeldSecrets(["hunter2x"])
    result = service_module._error_result(f"{TOOL}: hunter2x", held, tool=TOOL, cause="timed out")
    assert ms.text_of(result) == f"{TOOL}: timed out"


def test_an_error_hidden_whole_with_a_held_colon_keeps_the_cause_too() -> None:
    held = HeldSecrets([": hunter2x"])
    result = service_module._error_result(f"{TOOL}: hunter2x", held, tool=TOOL, cause="timed out")
    assert ms.text_of(result) == f"{TOOL}: timed out"


AWKWARD = ["IP-1", "-1]", "REDACTED", "]", "-", ": x", " x:", "fakenum", "deadbeef", "read:", "x:"]


@pytest.mark.parametrize("held", AWKWARD)
async def test_an_error_shows_no_more_of_a_held_value_than_the_message_masked_whole_would(
    tmp_path: Path, held: str
) -> None:
    """Whatever is held next to the name, what follows the name shows no more of it than the same
    text masked by itself, from its separator on."""
    service = make(tmp_path, key=held)
    only = HeldSecrets([held])
    for message in ("x", "boom", f"a {held} b", f": {held}", f"{held}: x", "x: x"):
        shown = ms.text_of(await ms.call(service, ms.Case(error=message)))
        assert shown.startswith(TOOL) or TOOL not in shown
        rest = shown[len(TOOL) :] if shown.startswith(TOOL) else shown
        alone = only.scrub(f": {message}", note=False)
        assert rest.lower().count(held.lower()) <= alone.lower().count(held.lower()), (
            held,
            message,
            shown,
        )
