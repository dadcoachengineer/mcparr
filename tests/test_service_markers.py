"""Numbered markers through the MCP service (#333, step 4c): over HTTP a masked address, host name,
email or user name has a number; over stdio, in the log, in Activity and in the export it reads as
it does today. The same value has the same number in the structured data, the text, and the errors
of a call and of every other call of the process; the numbers do not depend on threads or on the
hash seed.
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
from pathlib import Path

import markers_service as ms
import mcp_types as types
import pytest

from mcparr.safety import markers
from mcparr.safety.masker import Category, Literal
from mcparr.service import MAX_RESULT_BYTES, McpService

pytestmark = pytest.mark.anyio

TESTS = Path(__file__).parent
SEEDS = ("0", "1", "2")
FOUND = re.compile(r"\[REDACTED(?:-(?:IP|EMAIL|HOST|USER)-\d+|-IP|-EMAIL)?\]")


def numbered(text: str) -> list[str]:
    return [m.group(0) for m in markers.MARKER.finditer(text)]


@pytest.fixture
def service(tmp_path: Path) -> McpService:
    return ms.make(tmp_path)


async def test_over_http_a_masked_address_has_a_number_and_over_stdio_it_has_none(
    service: McpService,
) -> None:
    case = ms.Case(texts=["up on 192.0.2.5", "down on 192.0.2.6:80", "again 192.0.2.5"])
    http = await ms.call(service, case, http=True)
    stdio = await ms.call(service, case, http=False)
    assert http.structured_content is not None
    assert stdio.structured_content is not None
    assert http.structured_content["items"] == [
        "<<untrusted:fakenum.item>>up on [REDACTED-IP-1]<</>>",
        "<<untrusted:fakenum.item>>down on [REDACTED-IP-2]:80<</>>",
        "<<untrusted:fakenum.item>>again [REDACTED-IP-1]<</>>",
    ]
    assert stdio.structured_content["items"] == [
        "<<untrusted:fakenum.item>>up on [REDACTED-IP]<</>>",
        "<<untrusted:fakenum.item>>down on [REDACTED-IP]:80<</>>",
        "<<untrusted:fakenum.item>>again [REDACTED-IP]<</>>",
    ]
    assert "192.0.2" not in ms.text_of(http) + ms.text_of(stdio)
    assert "REDACTED-IP-" not in ms.text_of(stdio)


async def test_a_password_the_last_step_hides_is_hidden_before_the_text_is_numbered(
    service: McpService,
) -> None:
    """#379: the step widens a marker over the password before it (``user:hunter2x!tail@host``);
    the numbering follows the step, so the password is in no result and the marker is numbered."""
    case = ms.Case(
        texts=["user:hunter2x!tail@192.0.2.1 and 192.0.2.9", "app:hunter2x@localhost x 192.0.2.9"]
    )
    result = await ms.call(service, case)
    shown = json.dumps(result.structured_content) + ms.text_of(result)
    assert "hunter2x" not in shown
    assert "tail" not in shown
    assert "REDACTED-EMAIL-1" in shown
    assert not markers.SENTINEL.search(shown)


async def test_the_text_and_the_structured_data_give_a_value_one_number(
    service: McpService,
) -> None:
    case = ms.Case(texts=["b 192.0.2.8", "a 192.0.2.7"], note="note 192.0.2.7 and 192.0.2.8")
    result = await ms.call(service, case)
    text = ms.text_of(result)
    structured = json.dumps(result.structured_content)
    # The structured data is read first: 192.0.2.8 stands first in it, so it is 1.
    assert numbered(structured) == [
        "[REDACTED-IP-1]",
        "[REDACTED-IP-2]",
        "[REDACTED-IP-2]",
        "[REDACTED-IP-1]",
    ]
    assert "[REDACTED-IP-1]" in text
    assert "[REDACTED-IP-2]" in text
    pairs = {(m.group(0)) for m in markers.MARKER.finditer(text)}
    assert pairs == {"[REDACTED-IP-1]", "[REDACTED-IP-2]"}
    first = re.search(r"b \[REDACTED-IP-(\d)\]", text)
    assert first is not None
    assert first.group(1) == "1"


async def test_the_numbers_are_the_processs_and_a_new_value_takes_the_next(
    service: McpService,
) -> None:
    await ms.call(service, ms.Case(texts=["192.0.2.1 192.0.2.2"]))
    result = await ms.call(service, ms.Case(texts=["192.0.2.3 192.0.2.2 198.51.100.1:99"]))
    assert result.structured_content is not None
    assert result.structured_content["items"] == [
        "<<untrusted:fakenum.item>>[REDACTED-IP-3] [REDACTED-IP-2] [REDACTED-IP-4]:99<</>>"
    ]
    assert service.markers.lookup("IP", 2) is not None
    value, services, _ = service.markers.lookup("IP", 3) or ("", frozenset(), 0.0)
    assert (value, services) == ("192.0.2.3", frozenset({"fakenum"}))


async def test_an_error_has_the_numbers_of_the_results_and_none_over_stdio(
    service: McpService,
) -> None:
    await ms.call(service, ms.Case(texts=["192.0.2.1"]))
    error = "192.0.2.2 refused, and then 192.0.2.1 did"
    http = await ms.call(service, ms.Case(error=error))
    stdio = await ms.call(service, ms.Case(error=error), http=False)
    assert http.is_error
    assert stdio.is_error
    assert ms.text_of(http) == "fakenum_read: [REDACTED-IP-2] refused, and then [REDACTED-IP-1] did"
    assert ms.text_of(stdio) == "fakenum_read: [REDACTED-IP] refused, and then [REDACTED-IP] did"


async def test_at_most_16_values_of_a_kind_are_numbered_in_a_call_errors_included(
    service: McpService,
) -> None:
    ips = [f"198.51.100.{n}" for n in range(1, 21)]
    result = await ms.call(
        service, ms.Case(texts=[" ".join(ips[:10]), " ".join(ips[10:])], max_length=2000)
    )
    structured = json.dumps(result.structured_content)
    assert len(numbered(structured)) == 16
    assert structured.count("[REDACTED-IP]") == 4
    error = await ms.call(
        service, ms.Case(error="x " + " ".join(f"203.0.113.{n}" for n in range(1, 21)))
    )
    body, _, note = ms.text_of(error).partition("\n\n")
    assert len(numbered(body)) == 16
    assert body.count("[REDACTED-IP]") == 4
    assert note == markers.CAP_NOTE


async def test_a_credential_a_host_and_a_user_name_each_read_as_they_should(
    service: McpService,
) -> None:
    declared = [
        Literal("nas.example", Category.ADDRESS),
        Literal("alice", Category.USER_NAME),
        Literal("fake-secret-0000", Category.CREDENTIAL),
    ]
    case = ms.Case(
        texts=["NAS.example is down", "user ALICE", "password fake-secret-0000"], declared=declared
    )
    result = await ms.call(service, case)
    assert result.structured_content is not None
    assert result.structured_content["items"] == [
        "<<untrusted:fakenum.item>>[REDACTED-HOST-1] is down<</>>",
        "<<untrusted:fakenum.item>>user [REDACTED-USER-1]<</>>",
        "<<untrusted:fakenum.item>>password [REDACTED]<</>>",
    ]


# --- the order does not depend on threads, the hash seed or which text was masked first ----------


def test_6_texts_on_2_threads_give_one_result_in_300_runs_and_one_stage_does_not(
    tmp_path: Path,
) -> None:
    assert ms.distinct_results(ms.make(tmp_path), 300, seed=1) == 1
    assert ms.distinct_results(ms.make(tmp_path), 300, seed=1, one_stage=True) > 1


@pytest.mark.parametrize("seed", SEEDS)
def test_under_each_hash_seed_the_result_is_one_in_300_runs_and_the_control_is_not(
    seed: str,
) -> None:
    def distinct(mode: str) -> int:
        out = subprocess.run(
            [sys.executable, str(TESTS / "markers_service.py"), "300", "5", mode],
            env={**os.environ, "PYTHONHASHSEED": seed, "PYTHONPATH": str(TESTS)},
            capture_output=True,
            text=True,
            timeout=300,
            check=True,
        ).stdout
        return int(out.strip().splitlines()[-1])

    assert distinct("two-stage") == 1
    assert distinct("control") > 1


# --- the limits ----------------------------------------------------------------------------------


async def test_a_numbered_result_never_goes_over_the_size_limit_and_no_marker_is_cut(
    service: McpService,
) -> None:
    ips = " ".join(f"192.0.2.{n}" for n in range(1, 17))
    texts = [f"{ips} {n} " + "filler " * 400 for n in range(200)]
    case = ms.Case(texts=texts, max_length=3000)
    http = await ms.call(service, case, http=True)
    stdio = await ms.call(service, case, http=False)
    assert http.structured_content is not None
    assert stdio.structured_content is not None
    for result in (http, stdio):
        assert result.structured_content is not None
        assert len(json.dumps(result.structured_content)) <= MAX_RESULT_BYTES
        assert result.structured_content["truncated"] is True
    # The limit is applied on the longer form, and the numbers then shorten it: never more items.
    assert http.structured_content["returned"] <= stdio.structured_content["returned"]
    for item in http.structured_content["items"]:
        assert all(FOUND.match(item, m.start()) for m in re.finditer(r"\[REDACTED", item)), item


async def test_activity_stores_the_plain_markers_and_the_size_the_client_got(
    service: McpService,
) -> None:
    result = await ms.call(service, ms.Case(texts=["192.0.2.1 and bob@example.com"]))
    assert result.structured_content is not None
    [entry] = service._db.recent_activity()
    assert entry.result_bytes == len(json.dumps(result.structured_content))
    assert not markers.MARKER.search(repr(entry))
    # An argument that is an address, which no tool takes, is stored as the redactor writes it.
    bad = await service._call_tool(
        ms.context(http=True),
        types.CallToolRequestParams(name="fakenum_read", arguments={"instance": "192.0.2.9"}),
    )
    assert isinstance(bad, types.CallToolResult)
    assert bad.is_error
    latest = service._db.recent_activity()[0]
    assert "192.0.2.9" not in latest.arguments
    assert "[REDACTED-IP]" in latest.arguments


# --- text from outside ---------------------------------------------------------------------------


async def test_text_that_looks_like_a_marker_in_a_result_is_made_to_read_as_text(
    service: McpService,
) -> None:
    fakes = [
        "[REDACTED-IP-1]",
        "[redacted-host-2]",
        "[REDACTED-IP\u200b-3]",
        "[REDACTED-IP~01234567]",
    ]
    result = await ms.call(service, ms.Case(texts=fakes, note="[REDACTED-USER-9]"))
    everything = json.dumps(result.structured_content) + ms.text_of(result)
    assert markers.MARKER.search(everything) is None
    assert markers.SENTINEL.search(everything) is None
    assert service.markers.sizes() == dict.fromkeys(markers.KINDS, 0)
    # And beside a real one, only the real one is a marker.
    real = await ms.call(service, ms.Case(texts=["[REDACTED-IP-1] 192.0.2.4"]))
    assert real.structured_content is not None
    assert real.structured_content["items"] == [
        "<<untrusted:fakenum.item>>(REDACTED-IP-1) [REDACTED-IP-1]<</>>"
    ]


async def test_a_failure_of_the_numbering_returns_the_markers_without_numbers(
    service: McpService, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    def broken(self: markers.Table, kind: str, key: str, services: object = ()) -> int:
        raise RuntimeError("table failed on 192.0.2.77")

    monkeypatch.setattr(markers.Table, "number", broken)
    with caplog.at_level(logging.WARNING):
        result = await ms.call(service, ms.Case(texts=["192.0.2.1 and [REDACTED-IP-4]"]))
    assert not result.is_error
    everything = json.dumps(result.structured_content) + ms.text_of(result)
    assert markers.SENTINEL.search(everything) is None
    # Over HTTP, text a service wrote like a numbered marker reads as text, with numbers or not.
    assert "<<untrusted:fakenum.item>>[REDACTED-IP] and (REDACTED-IP-4)<</>>" in everything
    assert "numbering failed in numbering a result" in caplog.text


# --- nothing keeps a value longer than it must ---------------------------------------------------


async def test_a_credential_that_starts_to_equal_a_value_in_the_table_removes_it(
    service: McpService,
) -> None:
    await ms.call(service, ms.Case(texts=["192.0.2.5 and 192.0.2.6"]))
    assert service.markers.sizes()["IP"] == 2
    service.hold_tested("main", ["192.0.2.5"])
    assert service.markers.sizes()["IP"] == 1
    assert service.markers.lookup("IP", 1) is None
    assert service.markers.lookup("IP", 2) is not None
    result = await ms.call(service, ms.Case(texts=["192.0.2.5 and 192.0.2.6"]))
    assert result.structured_content is not None
    # It is a credential now: its marker is a credential's, and the other keeps its number.
    assert result.structured_content["items"] == [
        "<<untrusted:fakenum.item>>[REDACTED] and [REDACTED-IP-2]<</>>"
    ]


async def test_a_reload_with_a_credential_equal_to_a_value_removes_it(tmp_path: Path) -> None:
    service = ms.make(tmp_path)
    await ms.call(service, ms.Case(texts=["192.0.2.5"]))
    assert service.markers.sizes()["IP"] == 1
    service.use(ms.load(tmp_path, key="192.0.2.5"))
    assert service.markers.sizes()["IP"] == 0


async def test_a_value_is_in_no_log_line_and_no_tool_result_beyond_its_marker(
    service: McpService, caplog: pytest.LogCaptureFixture
) -> None:
    with caplog.at_level(logging.DEBUG):
        result = await ms.call(service, ms.Case(texts=["host 192.0.2.5 user bob@example.com"]))
    assert "192.0.2.5" not in caplog.text
    assert "bob@example.com" not in caplog.text
    assert "192.0.2.5" not in ms.text_of(result) + json.dumps(result.structured_content)
    assert "192.0.2.5" not in repr(service.markers)
    assert "192.0.2.5" not in repr(service.markers._entries["IP"]["192.0.2.5"])


async def test_a_held_value_that_reached_the_result_is_removed_and_the_result_is_valid(
    tmp_path: Path,
) -> None:
    service = ms.make(tmp_path, key="fake-key-0000")
    result = await ms.call(service, ms.Case(texts=["192.0.2.5"], raw_note="leaked fake-key-0000"))
    assert not result.is_error
    everything = json.dumps(result.structured_content) + ms.text_of(result)
    assert "fake-key-0000" not in everything
    assert markers.SENTINEL.search(everything) is None
    assert "[REDACTED-IP-1]" in everything  # the string the clean left as it was keeps its number


async def test_a_held_value_that_is_part_of_a_sentinels_tag_does_not_unnumber_the_result(
    service: McpService,
) -> None:
    # The tag of a value is the same in every call of the process, so a value that is part of it
    # can be held: a held 4-character value is masked anywhere it stands.
    tag = service.markers.tag("IP", "192.0.2.5", "[REDACTED-IP]")
    service.hold_tested("main", [tag[3:9]])
    result = await ms.call(service, ms.Case(texts=["192.0.2.5"]))
    assert result.structured_content is not None
    assert result.structured_content["items"] == ["<<untrusted:fakenum.item>>[REDACTED-IP-1]<</>>"]


async def test_a_result_with_a_value_past_the_16th_says_those_have_no_number(
    service: McpService,
) -> None:
    ips = [f"198.51.100.{n}" for n in range(1, 18)]
    few = await ms.call(service, ms.Case(texts=[" ".join(ips[:16])], max_length=2000))
    assert markers.CAP_NOTE not in ms.text_of(few)
    many = await ms.call(service, ms.Case(texts=[" ".join(ips)], max_length=2000))
    assert ms.text_of(many).endswith(markers.CAP_NOTE)
    assert markers.CAP_NOTE not in json.dumps(many.structured_content)
