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


# A login with no scheme (``user:password@host``) is read when the host has a dot or a port and
# the text holds the whole host. The forms below show the password today (#562, the same in 0.5.0).
# Each is a strict expected failure, so that the test says so when the gap is fixed.
_PW = "Zq9xK2mP7v"
_NO_SCHEME_DOTLESS = [
    f"user:{_PW}@nas",
    f"dial user:{_PW}@nas refused",
    f"server=user:{_PW}@nas/",
    f"remote=user:{_PW}@intranet refused",
]
_NO_SCHEME_CUT = [
    (f"dial user:{_PW}@irc.example.net refused", 22),
    (f"user:{_PW}@irc.example.net", 17),
    (f"dial user:{_PW}@irc.example.net", 21),
]


@pytest.mark.xfail(strict=True, reason="#562: a host with no dot and no port is not read")
@pytest.mark.parametrize("text", _NO_SCHEME_DOTLESS)
def test_a_login_with_no_scheme_and_a_host_with_no_dot_is_hidden(text: str) -> None:
    assert _PW not in redact(text)


@pytest.mark.xfail(strict=True, reason="#562: a login cut before its host's first dot is not read")
@pytest.mark.parametrize(("text", "limit"), _NO_SCHEME_CUT)
def test_a_login_with_no_scheme_cut_in_its_host_is_hidden(text: str, limit: int) -> None:
    assert _PW not in redact(text, max_length=limit)
