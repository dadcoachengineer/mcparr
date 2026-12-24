"""A result that the last check cleans keeps the numbers of the strings it leaves as they were
(#407). Over HTTP, an address has one number in every service: a held value that reached the
result, for whatever reason, must not take them from the strings it did not touch.

Three triggers, each one with a held password ``plex``: an instance named like it, a field an app
fills from a fixed list and that no masker reads (``agent`` is "tv.plex.agents.movie"), and
MCParr's own constant text in the label of a fence (``<<untrusted:plex.item.title>>``)."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import markers_service as ms
import mcp_types as types
import pytest
from pydantic import BaseModel

from mcparr import service as service_module
from mcparr.safety import markers
from mcparr.safety.redact import HeldSecrets
from mcparr.service import McpService, clean_result

pytestmark = pytest.mark.anyio

FIRST = "198.51.100.1 and 192.0.2.5"  # the first call gives them numbers 1 and 2
SHARED = "<<untrusted:fakenum.item>>library at [REDACTED-IP-2]<</>>"


async def seed(service: McpService) -> None:
    """Another service's answer: it gives 198.51.100.1 the number 1 and 192.0.2.5 the number 2."""
    result = await ms.call(service, ms.Case(texts=[FIRST]))
    assert result.structured_content is not None
    assert result.structured_content["items"] == [
        "<<untrusted:fakenum.item>>198.51.100.1 and [REDACTED-IP-2]<</>>".replace(
            "198.51.100.1", "[REDACTED-IP-1]"
        )
    ]


def everything(result: types.CallToolResult) -> str:
    return json.dumps(result.structured_content) + ms.text_of(result)


def no_leak(result: types.CallToolResult, *held: str) -> None:
    shown = everything(result)
    assert not result.is_error
    assert markers.SENTINEL.search(shown) is None
    assert "192.0.2.5" not in shown
    for value in held:
        assert value not in shown.replace("<<untrusted:plex", "")


async def test_an_instance_named_like_a_held_password_keeps_the_numbers_of_the_rest(
    tmp_path: Path,
) -> None:
    service = ms.make(tmp_path, key="plex", name="plex")
    await seed(service)
    result = await ms.call(service, ms.Case(texts=["library at 192.0.2.5"], instance="plex"))
    assert result.structured_content is not None
    assert result.structured_content["instance"] == "[REDACTED]"
    assert result.structured_content["items"] == [
        "<<untrusted:fakenum.item>>library at [REDACTED-IP-2]<</>>"
    ]
    assert "[REDACTED-IP-2]" in ms.text_of(result)
    no_leak(result)


async def test_a_field_filled_from_a_fixed_list_that_holds_the_word_keeps_the_numbers(
    tmp_path: Path,
) -> None:
    service = ms.make(tmp_path, key="plex")
    await seed(service)
    result = await ms.call(
        service, ms.Case(texts=["library at 192.0.2.5"], raw_note="tv.plex.agents.movie")
    )
    assert result.structured_content is not None
    assert result.structured_content["note"] == "tv.[REDACTED].agents.movie"  # the clean ran
    assert result.structured_content["items"] == [SHARED]
    no_leak(result)


async def test_mcparrs_own_kind_name_in_a_fence_label_is_not_hidden_and_keeps_the_numbers(
    tmp_path: Path,
) -> None:
    # The kind of this service is "fakenum": a password of that word is in every fence's label.
    service = ms.make(tmp_path, key="fakenum")
    await seed(service)
    result = await ms.call(service, ms.Case(texts=["library at 192.0.2.5"]))
    assert result.structured_content is not None
    assert result.structured_content["items"] == [SHARED]
    no_leak(result)


async def test_the_label_does_not_let_a_value_that_reaches_out_of_the_kind_name_show(
    tmp_path: Path,
) -> None:
    service = ms.make(tmp_path, key="fakenum.item>>secret")
    result = await ms.call(
        service, ms.Case(texts=["x"], raw_note="<<untrusted:fakenum.item>>secret<</>>")
    )
    assert result.structured_content is not None
    assert "secret" not in everything(result)
    assert "fakenum.item>>" not in json.dumps(result.structured_content["note"])


async def test_a_raw_text_that_looks_like_a_label_is_cleaned_after_the_kind_name(
    tmp_path: Path,
) -> None:
    service = ms.make(tmp_path, key="hunter2x")
    result = await ms.call(
        service, ms.Case(texts=["x"], raw_note="<<untrusted:fakenum.hunter2x>>text<</>>")
    )
    assert result.structured_content is not None
    assert "hunter2x" not in everything(result)


async def test_a_string_the_clean_changes_has_no_sentinel_and_no_number(tmp_path: Path) -> None:
    service = ms.make(tmp_path, key="plex")
    tag = service.markers.tag("IP", "192.0.2.5", "[REDACTED-IP]")
    result = await ms.call(
        service,
        ms.Case(
            texts=["library at 192.0.2.5"], raw_note=f"plex [REDACTED-IP~{tag}] [REDACTED-IP~0]"
        ),
    )
    assert result.structured_content is not None
    # The note is cleaned: the word is gone and its marker is the plain one (the forged sentinel's
    # token is the call's), and the item beside it has its number.
    assert result.structured_content["note"] == "[REDACTED] [REDACTED-IP] (REDACTED-IP~0)"
    assert result.structured_content["items"] == [
        "<<untrusted:fakenum.item>>library at [REDACTED-IP-1]<</>>"
    ]
    no_leak(result)


async def test_the_numbers_stay_in_order_and_at_16_when_the_check_cleans(tmp_path: Path) -> None:
    service = ms.make(tmp_path, key="plex")
    ips = [f"198.51.100.{n}" for n in range(1, 18)]
    result = await ms.call(
        service,
        ms.Case(
            texts=["192.0.2.9", " ".join(ips)], raw_note="tv.plex.agents.movie", max_length=2000
        ),
    )
    assert result.structured_content is not None
    first, second = result.structured_content["items"]
    assert "[REDACTED-IP-1]" in first
    assert second.count("[REDACTED-IP-") == 15
    assert "[REDACTED-IP-16]" in second
    assert "[REDACTED-IP]" in second  # the 17th
    assert ms.text_of(result).endswith(markers.CAP_NOTE)
    no_leak(result)


async def test_a_held_value_that_is_part_of_a_number_marker_does_not_show_in_a_cleaned_result(
    tmp_path: Path,
) -> None:
    """The held ``IP-1`` is found in no string before the numbers are in: it is in
    ``[REDACTED-IP-1]``. Next to a clean, the result is returned without numbers."""
    service = ms.make(tmp_path, key="plex")
    service.hold_tested("main", ["IP-1"])
    result = await ms.call(
        service, ms.Case(texts=["at 192.0.2.5"], raw_note="tv.plex.agents.movie")
    )
    assert result.structured_content is not None
    assert result.structured_content["items"] == ["<<untrusted:fakenum.item>>at [REDACTED-IP]<</>>"]
    assert "IP-1" not in everything(result)
    no_leak(result)


async def test_a_cleaning_that_the_output_refuses_is_made_again_without_sentinels(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    service = ms.make(tmp_path, key="plex")
    real = service_module.clean_result
    calls: list[Any] = []

    def refused_once(
        model: Any, value: Any, held: Any, call: Any = None, kinds: Any = (), own: Any = ()
    ) -> Any:
        calls.append(call)
        if call is not None:
            return {"nonsense": 1}
        return real(model, value, held, None, kinds, own)

    monkeypatch.setattr(service_module, "clean_result", refused_once)
    result = await ms.call(
        service, ms.Case(texts=["at 192.0.2.5"], raw_note="tv.plex.agents.movie")
    )
    assert calls[0] is not None
    assert calls[1] is None
    assert result.structured_content is not None
    assert result.structured_content["items"] == ["<<untrusted:fakenum.item>>at [REDACTED-IP]<</>>"]
    no_leak(result)


async def test_over_stdio_a_clean_gives_the_markers_it_always_did(tmp_path: Path) -> None:
    service = ms.make(tmp_path, key="plex")
    result = await ms.call(
        service, ms.Case(texts=["at 192.0.2.5"], raw_note="tv.plex.agents.movie"), http=False
    )
    assert result.structured_content is not None
    assert result.structured_content["items"] == ["<<untrusted:fakenum.item>>at [REDACTED-IP]<</>>"]


async def test_a_held_value_that_is_part_of_a_sentinel_shows_no_part_of_it_in_a_cleaned_result(
    tmp_path: Path,
) -> None:
    service = ms.make(tmp_path, key="plex")
    tag = service.markers.tag("IP", "192.0.2.5", "[REDACTED-IP]")
    service.hold_tested("main", [tag])
    result = await ms.call(
        service, ms.Case(texts=["at 192.0.2.5"], raw_note="tv.plex.agents.movie")
    )
    assert result.structured_content is not None
    assert not result.is_error
    shown = everything(result)
    assert markers.SENTINEL.search(shown) is None
    assert tag not in shown
    assert "REDACTED-IP~" not in shown
    assert result.structured_content["items"] == [
        "<<untrusted:fakenum.item>>at [REDACTED-IP-1]<</>>"
    ]


def test_a_map_key_is_cleaned_like_a_value_and_one_left_as_it_was_keeps_its_sentinel() -> None:
    class Mapped(BaseModel):
        by_name: dict[str, str]
        rows: list[dict[str, Any]]

    table = markers.Table()
    held = HeldSecrets(["hunter2x"])
    with markers.numbering(table, "t") as call:
        kept = f"[REDACTED-IP~{call.token('IP', '192.0.2.5', '[REDACTED-IP]', 'a')}]"
        value = {
            "by_name": {kept: f"at {kept}", "hunter2x": f"hunter2x {kept}", "other": "hunter2x"},
            "rows": [{kept: "x", "k": [kept, "no hunter2x"]}],
        }
        cleaned = clean_result(Mapped, value, held, call)
    assert cleaned == {
        "by_name": {
            kept: f"at {kept}",
            "[REDACTED]": "[REDACTED] [REDACTED-IP]",
            "other": "[REDACTED]",
        },
        "rows": [{kept: "x", "k": [kept, "no [REDACTED]"]}],
    }


AWKWARD = [
    "IP-1",
    "-1]",
    "REDACTED",
    "]",
    "-",
    ": x",
    " x:",
    "fakenum",
    "deadbeef",
    "[REDACTED-IP-1]",
]


def counted(held: str, shown: str) -> int:
    """How often ``held`` is in ``shown``, not counting the kind's name at the front of a fence's
    label, which is MCParr's own."""
    return shown.replace("<<untrusted:fakenum.", "<<untrusted:").count(held)


@pytest.mark.parametrize("held", AWKWARD)
async def test_no_held_value_shows_over_http_that_the_plain_result_does_not(
    tmp_path: Path, held: str
) -> None:
    """With the kind's name held (so every fence's label holds a value) and another value that
    looks like a part of a marker, a sentinel or a number: what the result shows of it over HTTP,
    with numbers, is no more than over stdio, with none."""
    service = ms.make(tmp_path, key="fakenum")
    service.hold_tested("main", [held])
    case = ms.Case(texts=["at 192.0.2.5", f"x {held} 198.51.100.7 y"], raw_note="tv.fakenum.agents")
    http = await ms.call(service, case, http=True)
    stdio = await ms.call(service, case, http=False)
    assert counted(held, everything(http)) <= counted(held, everything(stdio))
    assert markers.SENTINEL.search(everything(http)) is None


async def test_the_kind_name_held_and_a_number_that_shows_a_held_value_leave_the_result_plain(
    tmp_path: Path,
) -> None:
    service = ms.make(tmp_path, key="fakenum")
    service.hold_tested("main", ["IP-1"])
    result = await ms.call(service, ms.Case(texts=["at 192.0.2.5"]))
    assert result.structured_content is not None
    assert result.structured_content["items"] == ["<<untrusted:fakenum.item>>at [REDACTED-IP]<</>>"]


async def test_a_value_that_reaches_out_of_the_kind_name_in_a_label_is_hidden_with_it(
    tmp_path: Path,
) -> None:
    service = ms.make(tmp_path, key="fakenum")
    service.hold_tested("main", ["kenum.it"])
    result = await ms.call(service, ms.Case(texts=["x"]))
    assert "kenum.it" not in everything(result)


async def test_only_a_dot_after_the_kind_name_marks_a_label(tmp_path: Path) -> None:
    service = ms.make(tmp_path, key="fakenum")
    result = await ms.call(
        service, ms.Case(texts=["x"], raw_note="<<untrusted:fakenum-item>>y<</>>")
    )
    assert result.structured_content is not None
    assert "fakenum" not in result.structured_content["note"]


async def test_a_lookalike_that_loses_a_bracket_does_not_hide_a_number_that_shows_a_value(
    tmp_path: Path,
) -> None:
    """Two held values, ``IP-1`` and ``]``: a text written like a sentinel is made to read as
    text, and loses a ``]`` that the number then takes back by one. The values are compared one by
    one, not as a sum."""
    service = ms.make(tmp_path, key="fakenum")
    service.hold_tested("main", ["IP-1", "]"])
    for n in range(1, 11):
        await ms.call(service, ms.Case(texts=[f"198.51.100.{n}"]))
    case = ms.Case(texts=["192.0.2.50-up-[REDACTED-IP~deadbeef]"])
    http = await ms.call(service, case, http=True)
    stdio = await ms.call(service, case, http=False)
    assert counted("ip-1", everything(http).lower()) <= counted("ip-1", everything(stdio).lower())
