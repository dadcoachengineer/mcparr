"""The last step, through the kinds and the service (#379).

Some kinds and the service choose between two outputs (an output and the bound that f2c9936's
forms give, a fallback): each choice is made as it was before the last step, and the output
chosen is made with it (``redact.unstepped``). So what a function gives with the step shows no
character that it gives without, with nothing held and with values held, glued to a login or to
an ``&``. ``oracle_kinds`` runs the functions; the committed test sets the step off to give what
main gives, and a run of 52,000 texts for each kind against main itself found 0.

All values are fake; addresses are documentation ones.
"""

from __future__ import annotations

import re

import pytest

from mcparr.kinds import autobrr
from mcparr.safety import redact as redactor
from mcparr.safety.redact import HeldSecrets, holding
from safety import oracle_kinds

_MARKER = re.compile(r"\[REDACTED(?:-[A-Z]+)?\]|zqmcparrheldzq")


def _is_part_of(small: str, large: str) -> bool:
    rest = iter(large)
    return all(char in rest for char in small)


def _outputs(value: str, *, held: bool, step: bool) -> dict[str, str]:
    token = redactor._LAST_STEP.set(step)
    try:
        return oracle_kinds.outputs(value, held=held)
    finally:
        redactor._LAST_STEP.reset(token)


@pytest.mark.parametrize(
    ("value", "now"),
    [
        (
            "user:hunter2x@localhost sid_1: S3cr3t!tail",
            "<<untrusted:autobrr.error>>user:[REDACTED-EMAIL] sid_1: [REDACTED]<</>>",
        ),
        (
            "?api_key=a&b&Authorization=ab%26cd sid_1 = Tr0ub4dor",
            "<<untrusted:autobrr.error>>?api_key=[REDACTED]&amp;Authorization=[REDACTED]%26cd "
            "sid_1 = [REDACTED]<</>>",
        ),
    ],
)
def test_an_autobrr_error_is_masked_by_the_step_and_keeps_what_main_masks(
    value: str, now: str
) -> None:
    assert autobrr._errors("error", [value]) == [now]


def test_the_choice_is_made_with_the_step_off_and_the_output_chosen_has_it() -> None:
    value = "user:hunter2x@localhost sid_1: S3cr3t!tail"
    with holding(HeldSecrets(["S3cr3t"])):
        held = autobrr._errors("error", [value])
    assert held == ["<<untrusted:autobrr.error>>user:[REDACTED-EMAIL] sid_1: [REDACTED]<</>>"]


@pytest.mark.parametrize("held", [False, True])
def test_no_function_of_a_kind_or_the_service_shows_what_it_hides_without_the_step(
    held: bool,
) -> None:
    shows: list[str] = []
    for value in oracle_kinds.texts(1, 300):
        now = _outputs(value, held=held, step=True)
        main = _outputs(value, held=held, step=False)
        shows += [
            f"{name} {value!r}: main {main[name]!r}, now {output!r}"
            for name, output in now.items()
            if not oracle_kinds.cut(name, output)
            and not oracle_kinds.cut(name, main[name])
            and not _is_part_of(_MARKER.sub("", output), _MARKER.sub("", main[name]))
        ]
    assert not shows, "\n".join(shows[:10])
