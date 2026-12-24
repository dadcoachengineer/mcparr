"""A Tracearr API key, ``trr_pub_`` and 43 characters, is hidden by its prefix (#444).

The keys are made up. The token pass alone left about 1 in 100 showing: a run of letters and
digits that mixes cases less often than it changes class.
"""

from __future__ import annotations

import random
import string

import pytest

from mcparr.kinds.common import text as fenced
from mcparr.safety.redact import HeldSecrets, holding, redact

ALPHABET = string.ascii_letters + string.digits + "_-"
RNG = random.Random(452)  # noqa: S311 - made-up keys
BODIES = ["".join(RNG.choice(ALPHABET) for _ in range(43)) for _ in range(6000)]
FORMS = [
    "{}",
    "GET https://tracearr.example/api/v1/stats?x=1&k={} 200",
    "https://tracearr.example/{}/sessions",
    "Authorization: Bearer {}",
    "X-Api-Key: {}",
    "X-Tracearr-Key: {}",
    '{{"apiKey": "{}", "id": 5}}',
    '{{"note":"{}"}}',
    "key {} rejected",
    "(\"{}\"), '{}'",
]


def test_the_keys_are_not_all_found_by_the_other_passes() -> None:
    # The reason for the pass: with it taken out, some of these would show.
    from mcparr.safety import redact as module

    bare = [b for b in BODIES if module._token_pass("trr_pub_" + b) == "trr_pub_" + b]
    assert len(bare) > 10


@pytest.mark.parametrize("form", FORMS)
def test_no_made_up_key_shows_in_any_form(form: str) -> None:
    for body in BODIES:
        shown = redact(form.replace("{}", "trr_pub_" + body))
        assert body[:10] not in shown, form
        assert body[-10:] not in shown, form
        assert "trr_pub_" + body[:6] not in shown, form


def test_a_key_with_a_dash_or_underscore_at_its_ends_is_hidden_whole() -> None:
    for body in ("-" + "a" * 42, "_" * 43, "a" * 42 + "-", "A_-" * 14 + "z", "-" * 43):
        assert redact(f"k=trr_pub_{body}.") == "k=[REDACTED]."


def test_a_key_of_more_than_43_characters_is_hidden_to_the_end_of_its_run() -> None:
    assert redact("trr_pub_" + "a1" * 40 + " ok") == "[REDACTED] ok"


@pytest.mark.parametrize(
    "text",
    [
        "trr_pub_short",
        "trr_pub_" + "z" * 19,
        "xtrr_pub_" + "z" * 43,
        "trr_pubx_" + "z" * 19,
        "TRR_PUB_" + "z" * 43,
        "trr_public_key_setting_is_documented_here",
    ],
)
def test_what_is_not_such_a_key_is_left_alone(text: str) -> None:
    assert redact(text) == text


def test_a_cut_leaves_no_piece_of_a_key_in_the_redactors_own_limit() -> None:
    for body in BODIES[:300]:
        key = "trr_pub_" + body
        for end in range(len("GET ") + 8, len(key) + 5, 5):
            shown = redact("GET " + key + " tail", max_length=end)
            assert body[:4] not in shown, (end, shown)


@pytest.mark.parametrize("start", range(0, 540, 11))
def test_a_cut_of_a_fenced_text_leaves_no_piece_of_a_key(start: int) -> None:
    for body in BODIES[:40]:
        line = "x" * start + " trr_pub_" + body + " " + "y" * 30
        shown = fenced("docker", "log.line", line, max_length=500) or ""
        assert body[:6] not in shown
        assert body[-6:] not in shown


def test_a_held_value_beside_a_key_is_still_hidden() -> None:
    held = HeldSecrets(["fake-api-key-0000"])
    with holding(held):
        shown = redact("trr_pub_" + BODIES[0] + " fake-api-key-0000")
    assert shown == "[REDACTED] [REDACTED]"
