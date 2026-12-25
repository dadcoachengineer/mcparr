"""A setting that is offered does something (#333, 4b): for each service on the masker and each of
the kinds it offers that are found by value (tracker names, display names, IRC nicks), a real tool
call over a fixture that holds a value of the kind, in its field and in another text.

With the setting on "mask" the value is nowhere in the result, in none of its written forms; with
"show" it is there; and the default, which shows the first two, is what a call with no policy
gives. A kind a service offers with no fixture here fails the first test.
"""

from __future__ import annotations

import html
import json
from urllib.parse import quote, quote_plus

import pytest
from kind_harness import call
from masking_names_cases import CASES, NameCase

from mcparr.kinds import KINDS
from mcparr.masking_policy import DEFAULT_SHOWN, MaskPolicy, ValueKind
from mcparr.safety import shown
from mcparr.tools.registry import ToolOutput

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("still_clocks")]

NAMES = (
    ValueKind.TRACKER_NAME,
    ValueKind.DISPLAY_NAME,
    ValueKind.IRC_NICK,
    ValueKind.DEVICE_NAME,
)


def forms(value: str) -> set[str]:
    """The ways a value is written in a result."""
    written = {value, value.upper(), value.lower(), quote(value, safe=""), quote_plus(value)}
    written |= {html.escape(value), json.dumps(value)[1:-1], value.replace(" ", "\u00ad ")}
    return {f for f in written if f}


async def result(case: NameCase, shows: frozenset[ValueKind] | None) -> str:
    """The case's tool called under a policy that shows ``shows`` (None: no policy at all)."""
    arguments = case.arguments or {}
    if shows is None:
        output, _ = await call(case.kind, case.tool, case.answers(case.value), arguments)
    else:
        offered = case.kind.values
        policy = MaskPolicy({case.service: shows & offered}, {case.service: offered})
        with shown.calling(policy, case.service):
            output, _ = await call(case.kind, case.tool, case.answers(case.value), arguments)
    return written(output)


def written(output: ToolOutput) -> str:
    return json.dumps(output.model_dump(mode="json")) + "\n" + output.text()


def test_every_name_a_service_offers_has_a_case() -> None:
    offered = {
        (name, kind) for name, service in KINDS.items() for kind in service.values & set(NAMES)
    }
    assert offered == {(c.service, c.name_kind) for c in CASES}


@pytest.mark.parametrize("case", CASES, ids=lambda c: f"{c.tool}-{c.name_kind.value}")
async def test_masked_the_value_is_nowhere_in_the_result(case: NameCase) -> None:
    out = await result(case, DEFAULT_SHOWN - {case.name_kind})
    for form in forms(case.value):
        assert form not in out, (case.tool, form)
    assert "[REDACTED]" in out
    assert case.beside in out


@pytest.mark.parametrize("case", CASES, ids=lambda c: f"{c.tool}-{c.name_kind.value}")
async def test_shown_the_value_is_in_the_result(case: NameCase) -> None:
    out = await result(case, DEFAULT_SHOWN | {case.name_kind})
    assert case.value in out
    assert not case.twice or case.value.upper() in out


@pytest.mark.parametrize("case", CASES, ids=lambda c: f"{c.tool}-{c.name_kind.value}")
async def test_the_default_gives_what_no_policy_gives(case: NameCase) -> None:
    default = await result(case, DEFAULT_SHOWN)
    if case.name_kind in DEFAULT_SHOWN:
        assert default == await result(case, None)
        assert case.value in default
    else:
        # A nick is hidden unless a setting shows it. With no policy at all nothing is declared,
        # so only what a kind always hid (autobrr's errors) is masked: not the same answer.
        for form in forms(case.value):
            assert form not in default, form
