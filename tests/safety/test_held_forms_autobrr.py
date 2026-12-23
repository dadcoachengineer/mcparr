"""Held values in autobrr's error text: the 0.4.1 bound (#134, #212, #300, #304).

Split from ``test_held_forms.py``, so that the kind's move to the shared masker (#333) edits
its own file. The cases are as they were."""

from __future__ import annotations

import anyio
import pytest
from time_limit import within

from mcparr.kinds.autobrr import (
    MAX_ERRORS,
    _error_as_before,
    _errors,
    _looser,
    _shows_other,
    _unfenced,
)
from mcparr.safety.redact import (
    REDACTED,
    HeldSecrets,
    holding,
    scrub_held,
    shows_more,
)

ZWSP = "\u200b"


@pytest.mark.parametrize("nick", ["irc-nickfakeuser01", "IRC-NICKfakeuser01"])
def test_an_autobrr_secret_overlapping_a_held_value_shows_no_part(nick: str) -> None:
    with holding(HeldSecrets(["fakeuser01"])):
        errors = _errors("network.error", [f"{nick} quit"], ["irc-nickfake"])
    assert errors == [f"<<untrusted:autobrr.network.error>>{REDACTED} quit<</>>"]


def test_an_autobrr_overlap_is_masked_when_the_0_4_1_bound_is_given() -> None:
    # The key glued before " = " runs past the shape's 64-character name limit only with the
    # mark path, so the error 0.4.1's passes give is the one returned: it hides the nick too.
    glued = "opsbot_irc_example_net_registered_with_sasl_mechanism_plain_password"
    text = f"{glued} = Zq7 rejected; irc-nickfakeuser01 quit"
    with holding(HeldSecrets(["fakeuser01"])):
        errors = _errors("network.error", [text], ["opsbot", "irc-nickfake"])
    assert len(errors) == 1
    assert "irc-nick" not in errors[0].lower()
    assert errors[0].endswith(f"rejected; {REDACTED} quit<</>>")


def test_an_overlap_fallback_never_shows_more_than_0_4_1() -> None:
    # Masking the overlapping secret first made 0.4.1's passes read "mark@example.org" as an
    # address, and the user information before it stopped matching: the password showed.
    text = "user:hunter2x@fakeuser01_bot@example.org refused"
    with holding(HeldSecrets(["fakeuser01"])):
        [error] = _errors("network.error", [text], ["fakeuser01_bot"])
        # 0.4.1's passes on the same secrets as _errors reads them (each also as marked).
        secrets = sorted({"fakeuser01_bot", scrub_held("fakeuser01_bot")}, key=len, reverse=True)
        bound = _error_as_before("network.error", text, secrets)
    assert "hunter2x" not in error
    assert "_bot" not in error
    assert not shows_more(_unfenced(error, "network.error"), _unfenced(bound, "network.error"))
    assert (
        error == f"<<untrusted:autobrr.network.error>>user:{REDACTED}@[REDACTED-EMAIL] refused<</>>"
    )


def test_a_user_name_in_a_secret_read_and_not_shown_is_not_noted() -> None:
    held = HeldSecrets(["fakeuser01"], watch=["fakeuser01"])
    with holding(held):
        _errors("network.error", ["connection refused"], ["fakeuser01_bot"])
    assert held.seen == set()
    with holding(held):
        _errors("network.error", ["nick fakeuser01 refused"], ["fakeuser01_bot"])
    assert held.seen == {"fakeuser01"}


GLUED = "opsbot_irc_example_net_registered_with_sasl_mechanism_plain_password"


def test_an_error_whose_bounds_both_show_more_is_masked_whole() -> None:
    # The new error shows more than 0.4.1's (the glued key), and 0.4.1's passes with the overlap
    # masked show the password 0.4.1's own error hid: neither is given.
    text = f"{GLUED} = Zq7 rejected; user:hunter2x@fakeuser01_bot@example.org quit"
    with holding(HeldSecrets(["fakeuser01"])):
        errors = _errors("network.error", [text], ["opsbot", "fakeuser01_bot"])
    assert errors == [f"<<untrusted:autobrr.network.error>>{REDACTED}<</>>"]
    assert "hunter2x" not in errors[0]


def test_an_error_is_looser_when_it_shows_a_value_its_bound_does_not() -> None:
    # The same words and characters, so only the value check tells them apart.
    field = "network.error"
    error = f"<<untrusted:autobrr.{field}>>fake user rejected<</>>"
    bound = f"<<untrusted:autobrr.{field}>>user fake rejected<</>>"
    assert not shows_more(_unfenced(error, field), _unfenced(bound, field))
    assert _looser(error, bound, field, ["fake user"])
    assert not _looser(bound, error, field, ["fake user"])


def test_a_user_name_is_noted_only_from_the_autobrr_errors_returned() -> None:
    held = HeldSecrets(["fakeuser01"], watch=["fakeuser01"])
    returned = [f"error {i} refused" for i in range(MAX_ERRORS)]
    with holding(held):
        assert len(_errors("network.error", [*returned, "nick fakeuser01 refused"])) == MAX_ERRORS
    assert held.seen == set()
    with holding(held):
        _errors("network.error", [*returned[1:], "nick fakeuser01 refused"])
    assert held.seen == {"fakeuser01"}


@pytest.mark.timing
def test_an_autobrr_error_with_a_run_of_overlaps_is_read_in_linear_time() -> None:
    # Each "abab" overlaps the one before it, back to the held value: checked against all taken
    # so far, 4 KB took about 30 s.
    text = "fakeheldab\u200b" + "ab" * (1 << 15)
    with holding(HeldSecrets(["fakeheldab"])):
        errors = within(3, lambda: _errors("network.error", [text], ["abab"]))
    assert errors == [f"<<untrusted:autobrr.network.error>>{REDACTED}<</>>"]


@pytest.mark.parametrize(
    ("held", "secret", "text"),
    [
        (["&knwP"], "NkS", "connect irc.example.net:6697 pass=NkS\\u0026knwP refused"),
        (
            ["\u00c5ngstr\u00f6m7"],
            "rmj",
            "connect irc.example.net:6697 pass=rmj%25c3%2585ngstr%25c3%25b6m7 refused",
        ),
        (
            ["\u2028sep9"],
            "yq",
            "connect irc.example.net:6697 pass=yq%25e2%2580%25a8sep9 refused",
        ),
        (
            ["\u00c5ngstr\u00f6m7"],
            "ke",
            "connect irc.example.net:6697 pass=ke%25c3%2585ngstr%25c3%25b6m7 refused "
            "&#197;ngstr&#246;m7eyJkrbyfZMoiA-60.MPpMr6DSps.",
        ),
        (
            ["\u00c5ngstr\u00f6m7"],
            "zp",
            "connect irc.example.net:6697 pass=zp&#197;ngstr&#246;m7 refused "
            "\u00c5ngstr\u00f6m7eyJNsQ7hNP3bQpMSr.KaNTgC5CuC_fv.hNPS&x=1",
        ),
    ],
)
def test_a_network_value_glued_to_a_form_held_since_0_4_1_is_not_shown(
    held: list[str], secret: str, text: str
) -> None:
    # 0.4.1 masked the secret at the edge the form gave it; the mark is no edge, so the error
    # would show the secret, and a token's payload too: the whole error is masked.
    with holding(HeldSecrets(held)):
        assert _errors("network.error", [text], [secret]) == [
            f"<<untrusted:autobrr.network.error>>{REDACTED}<</>>"
        ]


def test_an_autobrr_error_is_bounded_by_its_text_and_by_the_values_it_shows() -> None:
    field = "network.error"

    def fenced(text: str) -> str:
        return f"<<untrusted:autobrr.{field}>>{text}<</>>"

    # A piece the bound does not show.
    assert _shows_other(fenced("eyJhbGciOi.eyJzdWIi"), fenced(REDACTED), field, [])
    # A network value the bound shows only inside a longer word, which hides it there.
    assert _shows_other(fenced("pass NkS refused"), fenced("pass xNkSx refused"), field, ["NkS"])
    assert not _shows_other(
        fenced(f"pass {REDACTED} refused"), fenced("pass NkS refused"), field, ["NkS"]
    )


def test_an_autobrr_overlap_0_4_1_did_not_mask_is_bounded() -> None:
    # The secret overlaps the held value, and is masked with it; the token after it, which
    # 0.4.1 masked whole, would show its end.
    text = "token a$b!c*(d)eyJ0s38kTesd4ouNA.YYgDka-33AUWA.R"
    with holding(HeldSecrets(["a$b!c*(d)"])):
        assert _errors("network.error", [text], ["c*(d)e"]) == [
            f"<<untrusted:autobrr.network.error>>{REDACTED}<</>>"
        ]


def test_a_short_held_value_beside_a_removed_secret_is_still_masked() -> None:
    # The secret's marker joins "+" to the token after it; "+" is looked for again between the
    # marks (#212).
    text = "token 7j+eyJVwPwqH1B0AF.fvbqPCtCbfhZfzmYAcA.ch"
    with holding(HeldSecrets(["+", "7j"])):
        assert _errors("network.error", [text], ["7"]) == [
            f"<<untrusted:autobrr.network.error>>token {REDACTED}{REDACTED}{REDACTED}<</>>"
        ]


def test_the_same_long_autobrr_error_twice_is_bounded_both_times() -> None:
    error = "irc Z%c3%bcrich%2b%26%3c%3e:2001:db8::5 R" + ZWSP * 1100
    with holding(HeldSecrets(["Z\u00fcrich+&<>"])):
        errors = _errors("network.error", [error, error], ["R"])
    assert errors == [f"<<untrusted:autobrr.network.error>>{REDACTED}<</>>"] * 2


@pytest.mark.anyio
async def test_held_values_and_the_bound_reach_a_worker_thread() -> None:
    # Only the bound masks this error whole (see above), so it is masked only where the values
    # held, and the bound's own state, reach the thread the tool reads it in.
    error = "irc Z%c3%bcrich%2b%26%3c%3e:2001:db8::5 R"
    masked = [f"<<untrusted:autobrr.network.error>>{REDACTED}<</>>"]
    assert _errors("network.error", [error], ["R"]) != masked
    with holding(HeldSecrets(["Z\u00fcrich+&<>"])):
        errors = await anyio.to_thread.run_sync(_errors, "network.error", [error], ["R"])
    assert errors == masked
