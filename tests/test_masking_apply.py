"""The settings of #333 step 4b, for every service on the masker, through a real tool of each
(``tests/masking_apply_cases.py``): the default, each kind shown by itself, every kind shown, and
file paths masked, with values held in each written form.

Yardsticks, in the words of the requirement: the default gives what a call with no policy gives;
a kind that is shown is in the result and no other kind is; a held credential is in no result
whatever is shown, in any form written here; and a path is masked only where the service has paths
and the operator masks them.
"""

from __future__ import annotations

import html
from urllib.parse import quote

import pytest
from kind_harness import call, dumped
from masking_apply_case import Case
from masking_apply_cases import CASES

from mcparr.masking_policy import MaskPolicy
from mcparr.masking_policy import ValueKind as V
from mcparr.safety import shown
from mcparr.safety.redact import HeldSecrets, holding
from mcparr.tools.registry import ToolOutput

pytestmark = [pytest.mark.anyio, pytest.mark.usefixtures("still_clocks")]

KEY = "Zq9-fake-key-0000"
PIECES = {"address": "192.0.2.50", "email": "amy@example.com", "user_name": "jsmith"}
PATH = "/mnt/media/tv"
HOSTILE = f"srv {PIECES['address']} mail {PIECES['email']} user jsmith key {KEY} path {PATH}"
FORMS = (KEY, KEY.upper(), quote(KEY, safe=""), html.escape(KEY), KEY.replace("-", "\u00ad-"))
WRITTEN = "srv " + " then ".join(FORMS) + " at 192.0.2.50"
HELD = HeldSecrets((KEY, "jsmith"), user_names=("jsmith",))
DEFAULT = frozenset({V.FILE_PATH, V.TRACKER_NAME, V.DISPLAY_NAME})


async def result(case: Case, text: str, kinds: frozenset[V] | None) -> str:
    """The case's tool called with ``text`` in its free-text field, under a policy that shows
    ``kinds`` (None: no policy at all)."""
    answers = case.answers(text)
    policy = None
    if kinds is not None:
        offered = case.kind.values
        policy = MaskPolicy({case.service: kinds & offered}, {case.service: offered})
    with holding(HELD):
        if policy is None:
            output, _ = await _call(case, answers)
        else:
            with shown.calling(policy, case.service):
                output, _ = await _call(case, answers)
    return dumped(output)


async def _call(case: Case, answers: object) -> tuple[ToolOutput, object]:
    return await call(
        case.kind,
        case.tool,
        answers,  # type: ignore[arg-type]
        case.arguments,
        files=case.files,
        others=case.others,
        options=case.options,
    )


@pytest.mark.parametrize("case", CASES, ids=lambda case: f"{case.service}-{case.tool}")
async def test_the_default_gives_what_no_policy_gives(case: Case) -> None:
    assert await result(case, HOSTILE, DEFAULT) == await result(case, HOSTILE, None)


@pytest.mark.parametrize("case", CASES, ids=lambda case: f"{case.service}-{case.tool}")
@pytest.mark.parametrize("kind", list(PIECES))
async def test_a_kind_shown_by_itself_is_in_the_result_and_no_other_is(
    case: Case, kind: str
) -> None:
    out = await result(case, HOSTILE, DEFAULT | {V(kind)})
    assert PIECES[kind] in out
    for other, piece in PIECES.items():
        if other != kind:
            assert piece not in out, (case.service, kind, other)
    assert KEY not in out


@pytest.mark.parametrize("case", CASES, ids=lambda case: f"{case.service}-{case.tool}")
async def test_with_everything_shown_no_credential_is_in_a_result(case: Case) -> None:
    everything = DEFAULT | {V.ADDRESS, V.EMAIL, V.USER_NAME, V.IRC_NICK}
    out = await result(case, HOSTILE, everything)
    for piece in PIECES.values():
        assert piece in out
    for text in (HOSTILE, WRITTEN):
        out = await result(case, text, everything)
        for form in FORMS:
            assert form not in out, (case.service, form)


@pytest.mark.parametrize("case", CASES, ids=lambda case: f"{case.service}-{case.tool}")
async def test_a_path_is_masked_only_where_the_service_has_paths_and_the_operator_masks_them(
    case: Case,
) -> None:
    shown_by_default = await result(case, HOSTILE, DEFAULT)
    masked = await result(case, HOSTILE, DEFAULT - {V.FILE_PATH})
    if case.extra.get("paths") is False:
        # A field the kind drops folders from whatever the setting: there is no path to mask.
        assert PATH not in shown_by_default
        assert PATH not in masked
        return
    assert PATH in shown_by_default or V.FILE_PATH not in case.kind.values
    assert (PATH not in masked) is (V.FILE_PATH in case.kind.values)
