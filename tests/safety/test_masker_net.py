"""The masker shows nothing the redactor hides, also behind a session value with a login (#550).

The redactor's last step finds a key by its name. A value the masker hid whole can take the name
of the next key with it, so the step has nothing to find in the masker's answer. The net that
compares the two (``_as_much_as_redact``) must hold the redactor's answer with the step, and must
run where there is no value found but the passes fell back.
"""

from __future__ import annotations

import time

import pytest

from mcparr.kinds.common import text
from mcparr.safety.fence import strip_invisible
from mcparr.safety.masker import Declared, mask
from mcparr.safety.redact import HeldSecrets, holding, redact
from safety.test_masker_redactor import shows_what_redact_hides

LOGIN = "sid_1=user:hunter2x@192.0.2.1"
KEY = "Zq9xK2mP7vL4&Wy4tRb8nQe3s"


def shown(line: str, held: list[str] | None = None) -> list[int]:
    with holding(HeldSecrets(held or [])):
        masked = mask(line, Declared())
        redacted = redact(line)
    assert masked is not None
    return shows_what_redact_hides(strip_invisible(line), strip_invisible(masked), redacted)


def test_the_form_of_the_issue() -> None:
    line = f"{LOGIN},apikey: {KEY}"
    assert "Wy4t" not in (mask(line, Declared()) or "")
    assert shown(line) == []


@pytest.mark.parametrize("separator", [",", ";", "|", "%26", " ", ", ", "&"])
@pytest.mark.parametrize("name", ["apikey: ", "apikey=", "password=", "token: ", "api_key = "])
def test_other_names_and_signs(separator: str, name: str) -> None:
    line = f"{LOGIN}{separator}{name}{KEY}"
    assert shown(line) == [], line
    assert "Wy4tRb" not in (mask(line, Declared()) or ""), line


def test_a_second_key_behind_it_and_three_in_a_row() -> None:
    two = f"{LOGIN},apikey: {KEY};password=a1B2c3D4e5F6&g7H8"
    three = f"{two}|token: Qw8rT5yU1iO3&Pa6sD9fG2h"
    for line in (two, three):
        assert shown(line) == [], line
        found = mask(line, Declared()) or ""
        for piece in ("Wy4tRb", "g7H8", "Pa6sD9"):
            assert piece not in found, found


def test_a_held_value_in_it() -> None:
    line = f"{LOGIN},apikey: {KEY}"
    for held in (["hunter2x"], ["Zq9xK2mP7vL4"], ["Wy4tRb8nQe3s"], ["hunter2x", "Zq9xK2mP7vL4"]):
        assert shown(line, held) == [], held
        with holding(HeldSecrets(held)):
            found = mask(line, Declared()) or ""
        assert "Wy4tRb8nQe3s" not in found, (held, found)


def test_a_login_in_the_value_of_a_key() -> None:
    line = f"{LOGIN},apikey: user:Tok3nValue9@198.51.100.9&Wy4tRb8nQe3s"
    assert shown(line) == [], line


def test_as_a_whole_through_a_tool_result() -> None:
    line = f"{LOGIN},apikey: {KEY}"
    for field in ("message", "detail"):
        shown_text = text("svc", field, line) or ""
        assert "Wy4tRb8nQe3s" not in shown_text, shown_text
        assert "hunter2x" not in shown_text, shown_text


@pytest.mark.timing
def test_the_time_grows_with_the_text() -> None:
    def run(count: int) -> float:
        line = ", ".join(f"{LOGIN},apikey: {KEY}" for _ in range(count))
        best = float("inf")
        for _ in range(3):
            start = time.perf_counter()
            mask(line, Declared())
            best = min(best, time.perf_counter() - start)
        return best

    run(5)
    small, large = run(20), run(160)
    assert large < max(small, 0.02) * 40


def test_a_name_hidden_with_a_login_in_the_value_of_the_key_before_it() -> None:
    line = (
        "sid_1=user:hunter2x@192.0.2.1,apikey=a1B2c3D4e5F6;g7H8"
        "&api_key = user:hunter2x@192.0.2.1&api_key = user:hunter2x@192.0.2.1"
    )
    assert shown(line) == [], line
