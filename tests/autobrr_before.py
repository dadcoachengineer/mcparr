"""What autobrr's own passes gave for an error at f2c9936 (0.4.1), as the yardstick the tests of
its past leaks (#134, #208, #212, #296, #304) hold the kind to: no word, character or piece an error
shows that this one masked.

The kind no longer runs these passes (it moved to the shared masker, #333): they are kept here
because a yardstick must not be made of the code it measures. They use the redactor's own older
output (``redact_as_before``), which stays in ``mcparr.safety.redact`` for them.
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any, Final
from urllib.parse import unquote

from masking_autobrr import secrets

from mcparr.kinds import autobrr as ab
from mcparr.kinds.common import MESSAGE_LENGTH
from mcparr.safety.fence import FENCE_CLOSE, clean_text, fence, one_line
from mcparr.safety.redact import (
    HELD_MARK,
    REDACTED,
    REDACTED_HOST,
    last_step_within,
    redact_as_before,
    scrub_held,
    value_forms,
)
from mcparr.safety.release_names import HOST_NAME

_NICK_SUFFIX: Final = r"[0-9]*+"
_LOCAL_PART_AS_BEFORE: Final = re.compile(
    r"(?<![A-Za-z0-9._%+-])[A-Za-z0-9._%+-]++@(?:[A-Za-z0-9-]++\.)*+"
    rf"(?={re.escape(REDACTED)}|{HELD_MARK})"
)


def _scrub_as_before(value: str, values: Iterable[str]) -> str:
    for secret in values:
        pattern = re.escape(secret)
        if len(secret) < 4:
            suffix = "" if secret.isdigit() else _NICK_SUFFIX
            pattern = rf"(?<![A-Za-z0-9]){pattern}(?={suffix}(?![A-Za-z0-9]))"
        value = re.sub(pattern, REDACTED, value, flags=re.IGNORECASE)
    return value


def error_as_before(field: str, value: str, values: Iterable[str]) -> str | None:
    """The error f2c9936 gave for ``value`` read with the network ``values``, longest first."""
    ordered = sorted({*values}, key=len, reverse=True)
    text = redact_as_before(
        _scrub_as_before(clean_text(scrub_held(value)), ordered), keep_marks=True
    )
    text = HOST_NAME.sub(REDACTED_HOST, _LOCAL_PART_AS_BEFORE.sub(ab._LOCAL_PART_MASK, text))
    if text == "":
        return None
    shown, cut = last_step_within(redact_as_before(one_line(text)), MESSAGE_LENGTH)
    return fence(ab.KIND, field, shown, max_length=MESSAGE_LENGTH, cut=cut)


def unfenced(error: str | None, field: str) -> str:
    """The text inside the fence, whose markup is MCParr's own."""
    if error is None:
        return ""
    return error.removeprefix(f"<<untrusted:{ab.KIND}.{field}>>").removesuffix(FENCE_CLOSE)


def shown(error: str | None, values: Iterable[str]) -> set[str]:
    """The values any form of which ``error`` shows, in any case, as written or percent-decoded:
    as a word for a form shorter than 4 characters, anywhere for any other."""
    low = f"{error}\n{unquote(error)}".lower() if error is not None else ""
    return {
        value
        for value in values
        if any(
            re.search(rf"(?<![a-z0-9]){re.escape(form)}(?![a-z0-9])", low)
            if len(form) < 4
            else form in low
            for form in value_forms(value)
        )
    }


def errors_of(field: str, text: str, values: Iterable[str]) -> Any:
    return ab._errors(field, [text], secrets(*values))
