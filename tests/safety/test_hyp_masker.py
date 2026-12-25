"""Rule B (#367): the masker never shows what ``redact()`` hides.

For a text built from addresses, emails, logins before an address, keys, tokens and held values
glued to each other (``hyp_gen.mixed_texts``), each character that ``redact(text)`` hides however
its output is laid over the text is hidden by ``mask(text)``, as ``test_masker_redactor``'s
oracle (``shows_what_redact_hides``) judges. A text the masker hides whole counts as passing.
"""

from __future__ import annotations

from hypothesis import given

from mcparr.safety.fence import one_line, strip_invisible
from mcparr.safety.masker import Declared, mask
from mcparr.safety.redact import HeldSecrets, holding, redact
from safety.hyp_gen import mixed_texts, session_texts, tuned
from safety.test_masker_redactor import shows_what_redact_hides


@tuned(2000)
@given(mixed_texts())
def test_the_masker_shows_nothing_the_redactor_hides(case: tuple[str, list[str]]) -> None:
    _check(case)


@tuned(2000)
@given(session_texts())
def test_the_masker_shows_nothing_the_redactor_hides_behind_a_session_value(
    case: tuple[str, list[str]],
) -> None:
    _check(case)


def _check(case: tuple[str, list[str]]) -> None:
    value, held = case
    line = one_line(value)
    with holding(HeldSecrets(held)):
        masked = mask(line, Declared())
        redacted = redact(line)
    if masked is None:
        return
    found = shows_what_redact_hides(strip_invisible(line), strip_invisible(masked), redacted)
    assert found == [], (value, held, masked, redacted, found)
