"""Rule D (#367): a credential that nothing holds never shows when only a key's name or a shape
can tell it is one.

``test_hyp_held`` plants held values, which are found by the value, so the rules by name and by
shape never run alone there. Here nothing is held. What the redactor claims to hide without
holding it (``safety/redact.py``): a value after a credential name in a log, a query, a header, a
cookie, YAML, an environment variable or JSON, the password in a URL's user part, a ``Bearer``
value, a long run of hex, a long random-looking run of letters and digits, a JSON Web Token, and a
long number as the key of a download link. Strategies: ``hyp_unheld``.

A text is cut at any place for the name rules. A shape cannot be told in a piece, so a text with a
shape in it is cut only where no shape is split.
"""

from __future__ import annotations

import pytest
from hypothesis import given
from hypothesis import strategies as st

from mcparr.safety.redact import redact
from safety.hyp_gen import tuned
from safety.hyp_unheld import SUFFIXES, Case, KeyedCase, digit_keys, keyed, places_outside, shaped
from safety.test_hyp_held import answers, leak


def _assert_hidden(secret: str, value: str, limit: int) -> None:
    for name, answer in answers([], value, limit).items():
        assert leak([secret], answer) is None, (name, value, limit, answer.text)


def _cuts(case: KeyedCase) -> list[int]:
    """The cuts a case allows: anywhere, or only where the redactor reads the form as it is
    written (a whole value, or all of a login or none of it).

    A single-quoted value of small letters that a cut leaves open (``password='a 00``) is not read
    as a value, so the cut inside it and the one right after it are left out. That is no hole: a
    tool's text is masked first and cut after, so MCParr never cuts a text that is not masked yet
    (``redact`` alone, as these tests call it, cuts it as it stands)."""
    value, secret, where = case
    cuts = list(range(1, len(value) + 9))
    if where == "whole":
        return places_outside(value, secret)
    if where == "open quote":
        return places_outside(value, secret, through_end=True)
    if where == "all or none":
        return [n for n in cuts if n <= value.find(secret) or n >= len(value)]
    if where == "from the at":
        start = value.find(secret)
        end = start + len(secret) + (3 if value.startswith("%40", start + len(secret)) else 1)
        return [n for n in cuts if n <= start or n >= end]
    return cuts


@tuned(400)
@given(keyed(), st.data())
def test_a_secret_after_a_name_shows_at_no_cut(case: KeyedCase, data: st.DataObject) -> None:
    _assert_hidden(case[1], case[0], data.draw(st.sampled_from(_cuts(case))))


@tuned(400)
@given(shaped(), st.data())
def test_a_secret_with_a_shape_shows_where_no_cut_splits_it(
    case: Case, data: st.DataObject
) -> None:
    value, secret = case
    _assert_hidden(secret, value, data.draw(st.sampled_from(places_outside(value, secret))))


@tuned(300)
@given(digit_keys(), st.data())
def test_a_long_number_in_a_download_key_shows_where_no_cut_splits_it(
    case: Case, data: st.DataObject
) -> None:
    value, secret = case
    _assert_hidden(secret, value, data.draw(st.sampled_from(places_outside(value, secret))))


@pytest.mark.parametrize("suffix", SUFFIXES)
def test_each_name_the_redactor_knows_hides_its_value(suffix: str) -> None:
    """Every ending of ``_CREDENTIAL_SUFFIXES`` on its own, so that dropping one is found."""

    @tuned(40, most=4000)
    @given(keyed(suffix), st.data())
    def run(case: KeyedCase, data: st.DataObject) -> None:
        _assert_hidden(case[1], case[0], data.draw(st.sampled_from(_cuts(case))))

    run()


# A login with no scheme (``user:password@host``) before a host of one word and no port is read
# when the password looks like one (#562): 8 characters or more, no dot, a letter and a digit or a
# mark. Cut anywhere from the end of its ``@``, it is hidden too: ``test_a_secret_after_a_name_
# shows_at_no_cut`` draws those cuts. A shorter password, or one of one kind of character, is left
# shown, as ordinary text is as often as a login (``name:tag@latest``).
_PW = "Zq9xK2mP7v"


@pytest.mark.parametrize(
    "text",
    [
        f"user:{_PW}@nas",
        f"dial user:{_PW}@nas refused",
        f"server=user:{_PW}@nas/",
        f"remote=user:{_PW}@intranet refused",
        f"remote=user:{_PW}@192",
        f"user:{_PW}@",
        f"user:{_PW}%40nas",
    ],
)
def test_a_login_with_no_scheme_and_a_host_with_no_dot_is_hidden(text: str) -> None:
    assert _PW not in redact(text)


@pytest.mark.parametrize(
    ("text", "limit"),
    [
        (f"dial user:{_PW}@irc.example.net refused", 22),
        (f"user:{_PW}@irc.example.net", 17),
        (f"dial user:{_PW}@irc.example.net", 21),
    ],
)
def test_a_login_with_no_scheme_cut_in_its_host_is_hidden(text: str, limit: int) -> None:
    assert _PW not in redact(text, max_length=limit)


@pytest.mark.parametrize(
    "text",
    [
        "dial user:swordfish@nas",  # one kind of character
        "dial user:hunter2@nas",  # 7 characters
        "dial user:123456@nas",
        "dial admin:admin@nas",
        "dial user:Zq9.xK3mV@nas",  # a dot ends a word in a title or a version
        "Release:Name.2160p@Group",
        "requests:2.31.0@latest",
    ],
)
def test_a_password_that_does_not_look_like_one_is_left_shown_before_one_word(text: str) -> None:
    assert redact(text) == text
