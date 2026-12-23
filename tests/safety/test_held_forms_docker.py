"""Held values in Docker's log lines and health output (#133, #134).

Split from ``test_held_forms.py``, so that the kind's move to the shared masker (#333) edits
its own file. The cases are as they were."""

from __future__ import annotations

import unicodedata

import pytest

from mcparr.kinds import common, docker
from mcparr.safety.redact import (
    REDACTED,
    HeldSecrets,
    holding,
    shows_other,
)

NFD_HELD = unicodedata.normalize("NFD", "\u00c5ngstr\u00f6m7")


def test_a_docker_line_and_health_output_are_bounded_as_returned() -> None:
    text = "x&" + "deadbeef" * 5 + NFD_HELD
    with holding(HeldSecrets(["\u00c5ngstr\u00f6m7"])):
        line = docker._line(None, f"2026-12-20T00:00:00Z {text}".encode())
        health = docker._health_message(text)
    assert line.text == f"<<untrusted:docker.log.line>>{REDACTED}<</>>"
    assert health == f"<<untrusted:docker.health.output>>{REDACTED}<</>>"


@pytest.mark.parametrize(
    ("held", "raw"),
    [
        # A trim finds the end of a form 0.4.1 did not hold, and its mark keeps the address
        # after it from being masked.
        (
            ["caf\u00e9-pass", "x\u2029y"],
            b"2581-passeyJ5garyEpy6d.ARRc8DvZqY6toSm.B9noE&x%e2%80%a9y2001:db8::1e,",
        ),
        # A value found with the hidden character taken out, which 0.4.1 did not find.
        (
            ["a$b!c*(d)"],
            (
                "24b%2521c%252A%2528d%2529eyJsS8VnF2a.dtK9xqB1g-.ogJ9KQYfe80::1%eth0eyJKdFy%"
                "a$b!c*(d).fdcc67b&a$b!c\ufeff*(d)2001:db8::1e"
            ).encode(),
        ),
    ],
)
def test_a_docker_line_is_bounded_where_a_trim_or_a_hidden_character_differs(
    held: list[str], raw: bytes
) -> None:
    with holding(HeldSecrets(held)):
        line = docker._line(None, raw, first=True)
    assert line.text == f"<<untrusted:docker.log.line>>{REDACTED}<</>>"


def test_a_docker_line_cut_after_a_new_form_is_bounded() -> None:
    raw = ("2024-01-01T00:00:00.000000000Z note caf&#233;-pass " + "word " * 3000).encode()
    with holding(HeldSecrets(["caf\u00e9-pass"])):
        line = docker._line(None, raw, first=True)
    assert line.text == f"<<untrusted:docker.log.line>>{REDACTED}<</>>"


def test_a_docker_health_output_shows_no_more_than_with_0_4_1_forms() -> None:
    # Docker's cut ends inside the held value: the trim marks it, and the "..." after the mark
    # would be shown where the same output with 0.4.1's forms alone cuts it off.
    text = "Z\\u00FCrich\\u002B\\u0026\\u003C\\u003E@example.com\n"
    value = "y" * (docker.MAX_HEALTH_OUTPUT_BYTES - 6) + text + "..."
    held = HeldSecrets(["Z\u00fcrich+&<>"])
    with holding(held):
        shown = docker._health_message(value)
    with holding(held.as_before):
        before = docker._health_message(value)
    assert not shows_other(common.unfenced(shown), common.unfenced(before))
