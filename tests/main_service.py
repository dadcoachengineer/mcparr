"""What ``mcparr.service`` did before error results, labels and Activity moved to the shared
masker (#333, step 3, PR 5): its functions as main (2f77ffa) wrote them, kept to compare with.

``tests/safety/data/service_main_2f77ffa.json`` holds what they returned for the corpus, and the
tests check that these give the same, so that what the new code is compared with is main's own
code. Each has a form with no cut, which shows what main's cut left out; and ``held.as_before``
gives them the values 0.4.1 held, for the bound the move replaced (#134).
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from mcparr.safety.fence import clean_text
from mcparr.safety.redact import REDACTED, HeldSecrets, bounded, redact
from mcparr.service import MAX_ACTIVITY_ARGUMENTS, MAX_LABEL_LENGTH, _arguments_text


def label(value: object, *, cut: bool = True) -> str:
    text = value if isinstance(value, str) else ""
    shown = redact(clean_text(text[: MAX_LABEL_LENGTH * 4]))
    return shown[:MAX_LABEL_LENGTH].strip() if cut else shown.strip()


def held_label(held: HeldSecrets, value: object, *, cut: bool = True) -> str:
    text = value if isinstance(value, str) else ""

    def make(using: HeldSecrets) -> str:
        shown = redact(clean_text(using.scrub(text)[: MAX_LABEL_LENGTH * 4]))
        return shown[:MAX_LABEL_LENGTH].strip() if cut else shown.strip()

    return bounded(held, make, REDACTED)


def error_text(held: HeldSecrets | None, message: str) -> str:
    if held is None:
        return redact(message)
    return bounded(held, lambda using: redact(using.scrub(message)), REDACTED)


def activity_arguments(held: HeldSecrets, arguments: Mapping[str, Any], *, cut: bool = True) -> str:
    text = _arguments_text(arguments)
    limit = MAX_ACTIVITY_ARGUMENTS if cut else None
    return bounded(held, lambda using: redact(using.scrub(text))[:limit], REDACTED)
