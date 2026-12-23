"""What main's log wrote for a text: the redactor under the values of the call and the process."""

from __future__ import annotations

from mcparr.safety.redact import holding_for_log, redact


def redact_for_log(text: str) -> str:
    """:func:`~mcparr.safety.redact.redact` under :func:`~mcparr.safety.redact.holding_for_log`."""
    with holding_for_log():
        return redact(text)
