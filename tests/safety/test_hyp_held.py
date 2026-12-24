"""Rule A (#367): a held credential, planted anywhere in a text, never shows through any public
way out, whole or in a piece of 2 or more characters that the text around it cannot explain.

The ways out: ``redact()``, ``text()``, ``message()``, the numbered call (``text()`` inside
``markers.numbering``, then the finisher) and the masker (``mask_text``), each with the text cut
at any place. Strategies and the oracle: ``hyp_gen``. A held value of 8 characters or more is
found anywhere in a text, one of 4 to 7 only as a whole word, so a short one is planted only where
it stands as a word.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import nullcontext
from typing import NamedTuple

import pytest
from hypothesis import given
from hypothesis import strategies as st

from mcparr.kinds.common import message, text
from mcparr.safety import markers
from mcparr.safety.masker import mask_text
from mcparr.safety.redact import HeldSecrets, holding, redact
from safety.hyp_gen import (
    leaked,
    long_secrets,
    short_secrets,
    texts_with,
    tuned,
    words_at_cut,
)

Way = Callable[[str, int], str]


def _redact(value: str, limit: int) -> str:
    return redact(value, max_length=limit)


def _text(value: str, limit: int) -> str:
    return text("svc", "f", value, max_length=limit) or ""


def _message(value: str, limit: int) -> str:
    return message("svc", "f", value) or ""


def _numbered(value: str, limit: int) -> str:
    with markers.numbering(markers.Table(), "tool") as call:
        shown = text("svc", "f", value, max_length=limit) or ""
        return markers.Finisher(call).rewrite(shown)


def _masker(value: str, limit: int) -> str:
    return mask_text(value) or ""


WAYS: dict[str, Way] = {
    "redact": _redact,
    "text": _text,
    "message": _message,
    "numbered": _numbered,
    "masker": _masker,
}


class Shown(NamedTuple):
    """What a way showed, and the words its cut may have ended in (see ``hyp_gen.words_at_cut``)."""

    text: str
    words: tuple[str, ...]


def answers(secrets: list[str], value: str, limit: int) -> dict[str, Shown]:
    with holding(HeldSecrets(secrets)) if secrets else nullcontext():
        shown = {}
        for name, way in WAYS.items():
            # ``message`` always cuts at 500 and the masker does not cut.
            cut = 500 if name == "message" else limit
            words = () if name == "masker" else words_at_cut(value, cut)
            shown[name] = Shown(way(value, limit), words)
        return shown


def leak(secrets: list[str], shown: Shown) -> str | None:
    return leaked(secrets, shown.text, words_cut=shown.words)


@st.composite
def planted(
    draw: st.DrawFn, secrets: st.SearchStrategy[str], *, whole: bool, long: bool = False
) -> tuple[list[str], str, int]:
    chosen = draw(st.lists(secrets, min_size=1, max_size=2, unique=True))
    value = draw(texts_with(chosen, whole_word_only=whole, longest=480 if long else 0))
    limit = draw(st.integers(1, len(value) + 8))
    return chosen, value, limit


@tuned(250)
@given(planted(long_secrets(), whole=False))
def test_a_long_held_credential_shows_in_no_answer_at_any_cut(
    case: tuple[list[str], str, int],
) -> None:
    secrets, value, limit = case
    for name, answer in answers(secrets, value, limit).items():
        assert leak(secrets, answer) is None, (name, secrets, value, answer)


@tuned(150)
@given(planted(short_secrets(), whole=True))
def test_a_short_held_credential_shows_in_no_answer_at_any_cut(
    case: tuple[list[str], str, int],
) -> None:
    secrets, value, limit = case
    for name, answer in answers(secrets, value, limit).items():
        assert leak(secrets, answer) is None, (name, secrets, value, answer)


@tuned(120)
@given(planted(long_secrets(), whole=False, long=True))
def test_a_held_credential_shows_in_no_answer_of_a_text_that_message_cuts(
    case: tuple[list[str], str, int],
) -> None:
    secrets, value, _ = case
    for name, answer in answers(secrets, value, 500).items():
        assert leak(secrets, answer) is None, (name, secrets, value, answer)


def test_the_oracle_sees_a_piece_of_a_secret_and_not_a_word_of_the_vocabulary() -> None:
    assert leaked(["Zq9xK3mV7wP"], "a Zq9xK3 b") == "zq"
    assert leaked(["Zq9xK3mV7wP"], "a v7wp") == "v7"
    assert leaked(["Zq9xK3mV7wP"], "login failed [REDACTED]") is None
    assert leaked(["a%21bcdefgh"], "x a%21bcdefgh") is not None
    assert leaked(["3q9xk3mv7wp"], "k%339xK3MV7WP")


def test_the_oracle_excuses_the_end_of_a_cut_only_where_the_text_goes_on_with_that_word() -> None:
    cut = "a lo…[truncated before redaction]"
    assert leaked(["xxlo0000"], cut) == "lo"
    assert leaked(["xxlo0000"], cut, words_cut=("login",)) is None
    assert leaked(["xxlo0000"], cut, words_cut=("lowest",)) == "lo"
    assert leaked(["xxlo0000"], "a lo", words_cut=("login",)) is None
    assert leaked(["xxlo0000"], "a lo ok", words_cut=("login",)) == "lo"


def test_the_words_a_cut_may_have_ended_in_are_found_whole() -> None:
    assert "reading" in words_at_cut("password=x lorem reading and more", 22)
    assert words_at_cut("short", 50)[-1] == "short"


@pytest.mark.parametrize("name", sorted(WAYS))
def test_each_way_hides_a_secret_in_a_plain_line(name: str) -> None:
    secrets = ["Zq9xK3mV7wPb"]
    answer = answers(secrets, "login failed password=Zq9xK3mV7wPb ok", 300)[name]
    assert leak(secrets, answer) is None
    assert "[REDACTED" in answer.text
