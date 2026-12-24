"""The four rare forms of the last step (``mcparr.safety.rare_forms``, #366): what each masks, where
each stops, and that harmless text is as it was on 491402c, the commit before the rules.

All values are fake; addresses are documentation ones.
"""

from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from masking_autobrr import read_errors

from mcparr.kinds.common import message, text, unfenced
from mcparr.safety import rare_forms
from mcparr.safety import redact as redactor
from mcparr.safety.masker import Declared, mask
from mcparr.safety.redact import HeldSecrets, holding, redact

R = "[REDACTED]"
E = "[REDACTED-EMAIL]"
DATA = Path(__file__).parent / "data"


@pytest.mark.parametrize(
    ("value", "now"),
    [
        ("The password is Tr0ub4dor&3xyz now", f"The password is {R} now"),
        ("Your password was Hunter2!xyz9, then", f"Your password was {R}, then"),
        ("password set to Hunter2!xyz9", f"password set to {R}"),
        ("Password changed to Hunter2!xyz9", f"Password changed to {R}"),
        ("pwd is Hunter2!xyz9", f"pwd is {R}"),
        ("passcode is Hunter2!xyz9", f"passcode is {R}"),
        ("password  is Hunter2!xyz9", f"password  is {R}"),
        ('password is "Tr0ub4dor!x"', f'password is "{R}"'),
        ("password is `Tr0ub4dor!x`.", f"password is `{R}`."),
        ("password is Tr0ub4dor!", f"password is {R}"),
        ("password is Correct-Horse-Battery9.", f"password is {R}."),
        (
            "password is Hunt3r!x and passphrase is Zq8#kLm2wx",
            f"password is {R} and passphrase is {R}",
        ),
        # The length: 8 to 128 characters.
        ("password is Hunt3r!", "password is Hunt3r!"),
        # The kinds: three of four, and a word that holds a letter and a digit, or a symbol that
        # is not the last character.
        ("password is hunter2hunter2", "password is hunter2hunter2"),
        ("password is Abcdefgh", "password is Abcdefgh"),
        ("password is Hunter-Horse", "password is Hunter-Horse"),
        ("password is Required!", "password is Required!"),
        ("password is Min.8-chars", "password is Min.8-chars"),
        ("password is Hunter-Horse9", f"password is {R}"),
        # A sentence about a password, the same words in the verb's place.
        ("Password is required.", "Password is required."),
        ("Your password was changed", "Your password was changed"),
        ("password to Hunter2!xyz9", "password to Hunter2!xyz9"),
        ("passwords are Hunter2!xyz9", "passwords are Hunter2!xyz9"),
        ("xpassword is Hunter2!xyz9", "xpassword is Hunter2!xyz9"),
        ("_password is Hunter2!xyz9", "_password is Hunter2!xyz9"),
        # Not the shape of a password.
        ("password is /etc/Hunter2!xyz9", "password is /etc/Hunter2!xyz9"),
        ("password is ~/Hunter2!xyz9", "password is ~/Hunter2!xyz9"),
        ("password is https://Hunter2.example/x1", "password is https://Hunter2.example/x1"),
        ("password is Fn(Hunter2!x)", "password is Fn(Hunter2!x)"),
        ("password is ${DB_PASSWORD_1}", "password is ${DB_PASSWORD_1}"),
        ("password is Config.Auth.Pass1", "password is Config.Auth.Pass1"),
        ("password is Show.Name.S01E02", "password is Show.Name.S01E02"),
        ("password is report-2024.pdf", "password is report-2024.pdf"),
        ("password is C:\\Users\\Hunter2!x", "password is C:\\Users\\Hunter2!x"),
        ("password is Show-Name-S01E02-GRP", "password is Show-Name-S01E02-GRP"),
        ("password is Movie-2021-Remux-GRP", "password is Movie-2021-Remux-GRP"),
        ("password is Sonarr-Backup_v4.zip", "password is Sonarr-Backup_v4.zip"),
        ("password has been changed to Hunter2!xyz9", f"password has been changed to {R}"),
        ("password was reset to Hunter2!xyz9", f"password was reset to {R}"),
        ("password updated to: Hunter2!xyz9", f"password updated to: {R}"),
        ("password was changed to protect it", "password was changed to protect it"),
        # A marker in the word (a held value a pass found in it) is one character of it, and
        # long enough for the whole: the rest goes, however short.
        ("password is [REDACTED]!tail9", f"password is {R}"),
        ("password is [REDACTED]!", "password is [REDACTED]!"),
        # Of two kinds of character with the marker: not the shape of a password.
        ("password is [REDACTED]!tail", "password is [REDACTED]!tail"),
        ("password is Tr0ub4dor[REDACTED]", f"password is {R}"),
        ("password is Hu[REDACTED]2!xyz9.", f"password is {R}."),
        ("password is Required[REDACTED]", "password is Required[REDACTED]"),
        ("password is [REDACTED]", "password is [REDACTED]"),
        ("password is [REDACTED][REDACTED]", "password is [REDACTED][REDACTED]"),
    ],
)
def test_a_password_in_a_sentence(value: str, now: str) -> None:
    assert redact(value) == now


def test_the_length_of_a_password_is_8_to_128_characters() -> None:
    assert rare_forms._is_password_shaped("aB3-" * 32)
    assert not rare_forms._is_password_shaped("aB3-" * 32 + "a")
    assert not rare_forms._is_password_shaped("aB3-xyz")
    assert rare_forms._is_password_shaped("aB3-xyzz")
    long = "password is " + "aB3-" * 33
    assert rare_forms.apply(long)[0] == long


@pytest.mark.parametrize(
    "value",
    [
        "Passwort ist Hunter2!xyz9",
        "La contraseña es Hunter2!xyz9",
        "Le mot de passe est Hunter2!xyz9",
        "Пароль: Hunter2!xyz9 ok",
        "パスワードは Hunter2!xyz9",
    ],
)
def test_a_password_in_another_language_is_left_as_the_passes_give_it(value: str) -> None:
    with_step = redact(value)
    token = redactor._LAST_STEP.set(False)
    try:
        assert with_step == redact(value)
    finally:
        redactor._LAST_STEP.reset(token)


@pytest.mark.parametrize(
    "prefix",
    [
        "ABIA",
        "ACCA",
        "AGPA",
        "AIDA",
        "AIPA",
        "AKIA",
        "ANPA",
        "ANVA",
        "APKA",
        "AROA",
        "ASCA",
        "ASIA",
    ],
)
def test_an_access_key_id_of_each_documented_prefix(prefix: str) -> None:
    assert redact(f"key {prefix}IOSFODNN7EXAMPLE ok") == f"key {R} ok"


@pytest.mark.parametrize(
    ("value", "now"),
    [
        ("AKIAIOSFODNN7EXAMPLE.", f"{R}."),
        ("key_AKIAIOSFODNN7EXAMPLE", f"key_{R}"),
        ("AKIAIOSFODNN7EXAMPLE,ASIAIOSFODNN7EXAMPLE", f"{R},{R}"),
        ("AKIA" + "A" * 15, "AKIA" + "A" * 15),
        ("AKIA" + "A" * 17, "AKIA" + "A" * 17),
        ("xAKIAIOSFODNN7EXAMPLE", "xAKIAIOSFODNN7EXAMPLE"),
        ("AKIAIOSFODNN7EXAMPLEx", "AKIAIOSFODNN7EXAMPLEx"),
        ("akiaiosfodnn7example", "akiaiosfodnn7example"),
        ("AKIAIOSFODNN7EXAMP-E", "AKIAIOSFODNN7EXAMP-E"),
        ("AWPAIOSFODNN7EXAMPLE", "AWPAIOSFODNN7EXAMPLE"),
        ("AKIB" + "A" * 16, "AKIB" + "A" * 16),
        ("AKIA IOSFODNN7EXAMPLE", "AKIA IOSFODNN7EXAMPLE"),
    ],
)
def test_an_access_key_id_is_a_word_of_its_own(value: str, now: str) -> None:
    assert redact(value) == now


@pytest.mark.parametrize(
    ("value", "now"),
    [
        ("u:Pass1234%2540example.com", f"u:{E}"),
        ("http://u:Pass1234%2540example.com/x", f"http://u:{E}/x"),
        ("http://u:Pa$$w0rd%2540198.51.100.7:8080/x", f"http://u:{E}:8080/x"),
        ("http://u:Pa$$w0rd%2540[2001:db8::1]/x", f"http://u:{E}/x"),
        # An "&" in the password. After it, a "=" shows that it begins a next parameter.
        ("user:Tr0ub4dor&3xyz%2540192.0.2.77", f"user:{E}"),
        ("http://admin:Tr0ub4dor&3xyz%2540nas.example.com/x", f"http://admin:{E}/x"),
        ("http://admin:a&amp;b&c1%2540db:5432/x", f"http://admin:{E}:5432/x"),
        (
            "https://example.com/?t=12:30&u=bob%2540x.example",
            "https://example.com/?t=12:30&u=bob%2540x.example",
        ),
        # An IPv6 host with no brackets: the passes find an address in some of these, not in others.
        ("user:hunter2x%25402001:db8::1", f"user:{E}"),
        ("user:hunter2x%2540fe80::1 tail", f"user:{E} tail"),
        ("user:hunter2x%2540::1", f"user:{E}"),
        ("user:hunter2x%2540::ffff:192.0.2.7", f"user:{E}"),
        ("http://u:Pa$$w0rd%2540localhost/x", f"http://u:{E}/x"),
        ("http://u:Pa$$w0rd%2540db:5432/x", f"http://u:{E}:5432/x"),
        ("http://u:p%2540ss%2540example.com/x", f"http://u:{E}/x"),
        # A host of one word with no port is read as the passes read it for ``%40``: not a host.
        ("http://u:Pa$$w0rd%2540db/x", "http://u:Pa$$w0rd%2540db/x"),
        # No login: no colon before it, or nothing between the colon and it.
        (
            "https://example.com/redirect?to=user%2540example.com",
            "https://example.com/redirect?to=user%2540example.com",
        ),
        ("https://example.com/%2540alice", "https://example.com/%2540alice"),
        ("https://example.com/u:%2540alice", "https://example.com/u:%2540alice"),
        ("pkg:npm/x%2540example.com", "pkg:npm/x%2540example.com"),
        ("100%2540 discount", "100%2540 discount"),
    ],
)
def test_a_login_with_an_at_encoded_twice(value: str, now: str) -> None:
    assert redact(value) == now


@pytest.mark.parametrize(
    ("value", "now"),
    [
        # All that is glued to it goes, however the "&" is written.
        ("QBT_SID_8080=abc123def&user=x tail", f"{R} tail"),
        ("qbt_sid_8080=abc123def&user=x", R),
        ("QBT_SID_8080: abc123def&x=1", R),
        ("QBT_SID_8080%3Dabc123def&x=1", R),
        ("a=1&QBT_SID_8080=abc123def&user=x", f"a=1&{R}"),
        ("QBT_SID_8080=abc123def; x=1&y=2", f"{R}; x=1&y=2"),
        ("QBT_SID_8080=abc123def&", R),
        ("QBT_SID_8080=abc123def&&x=1", R),
        ("QBT_SID_8080=abc123def&x", R),
        ("QBT_SID_8080=abc123def&amp;x=1 tail", f"{R} tail"),
        ("QBT_SID_8080=abc123def&#38;x=1&amp;y=2; z=3", f"{R}; z=3"),
        ("QBT_SID_8080=abc123def%26x=1", R),
        ('QBT_SID_8080="abc123def"&x=1', R),
        ("'QBT_SID_8080=abc123def&x=1' failed", f"'{R}' failed"),
        ('{"c":"QBT_SID_8080=abc123def&x=1","d":2}', f'{{"c":"{R}","d":2}}'),
        ("(QBT_SID_8080=abc123def&x=1).", f"({R})."),
        ("QBT_SID_8080=abc123def&amp;QBT_SID_8081=ab12&amp;y=2 tail", f"{R} tail"),
        ("QBT_SID_8080=abc123def&x=1,QBT_SID_8081=ab12&y=2", f"{R},{R}"),
        # Not a cookie's name, or no value.
        ("QBT_SID_8080=&user=x", "QBT_SID_8080=&user=x"),
        ("QBT_SID_8080&user=x", "QBT_SID_8080&user=x"),
        ("xQBT_SID_8080=abc123def&user=x", "xQBT_SID_8080=abc123def&user=x"),
        ("QBT_SID_=abc123def&user=x", "QBT_SID_=abc123def&user=x"),
        ("QBT_SID_808080=abc123def&user=x", "QBT_SID_808080=abc123def&user=x"),
    ],
)
def test_a_qbittorrent_cookie_with_an_ampersand_after_it(value: str, now: str) -> None:
    assert redact(value) == now


@pytest.mark.parametrize(
    ("value", "now"),
    [
        ("u:Pass1234%2540example.com", f"u:{E}"),
        ("u:Pa[REDACTED]ss12%2540example.com", f"u:{E}"),
        ("password is Hunter2!xyz9 ok", f"password is {R} ok"),
        # The kind's own pass reads the cookie's value to its end, and hides the next parameter too.
        ("QBT_SID_8080=abc123def&user=x", R),
        ("key AKIAIOSFODNN7EXAMPLE ok", f"key {R} ok"),
    ],
)
def test_the_rules_hold_in_an_autobrr_error(value: str, now: str) -> None:
    assert read_errors("error", [value]) == [f"<<untrusted:autobrr.error>>{now}<</>>"]


@pytest.mark.parametrize(
    "value",
    [
        "main.py:42:Pass1234%2540example.com ok",
        "a.py:42:7:Pass1234%2540example.com",
        "x.py:123456:Pass1234%2540example.com",
    ],
)
def test_no_text_is_read_as_a_password_after_a_line_number(value: str) -> None:
    assert rare_forms.apply(value)[0] == value


def test_the_line_number_rule_is_the_redactors() -> None:
    assert rare_forms._AFTER_LINE == redactor._AFTER_LINE


def test_the_rules_hold_on_every_path() -> None:
    value = "password is Hunter2!xyz9 AKIAIOSFODNN7EXAMPLE QBT_SID_8080=abc123def&user=x"
    for output in (
        redact(value),
        unfenced(text("s", "f", value)),
        unfenced(message("s", "f", value)),
        unfenced(text("s", "f", value, declared=Declared(()))),
        mask(value, Declared(())) or "",
    ):
        for secret in ("Hunter2!xyz9", "AKIAIOSFODNN7EXAMPLE", "abc123def"):
            assert secret not in output


@pytest.mark.parametrize("tail", ["&user=x", "&ref=Zx9Qw3Er", '"&a=b', "&amp;a=b"])
def test_a_held_value_beside_a_cookie_shows_no_more_than_with_none_held(tail: str) -> None:
    value = f"hunter2x QBT_SID_8080=abc123def{tail}"
    declared = Declared(())
    with holding(HeldSecrets(("hunter2x",))):
        assert unfenced(text("s", "f", value, declared=declared)) == f"{R} {R}"
        assert redact(value) == f"{R} {R}"


def test_the_markers_of_the_module_are_the_redactors() -> None:
    assert rare_forms._MARKER == redactor.REDACTED
    assert rare_forms._LOGIN_MARKER == redactor.REDACTED_EMAIL


def test_harmless_text_is_as_it_was_before_the_rules() -> None:
    rows = json.loads((DATA / "rare_forms_harmless_main_491402c.json").read_text("utf-8"))
    assert len(rows) >= 500
    changed = [(src, was, redact(src)) for src, was in rows if redact(src) != was]
    assert not changed, "\n".join(map(repr, changed[:10]))


@pytest.mark.parametrize(
    ("value", "now"),
    [
        # A word that is an access key ID by its form, and a double-encoded address: masked, as
        # an ID or an address of that form is, whatever the text around it says.
        ("Mount ASIAPACIFICREGION001 ready", f"Mount {R} ready"),
        (
            "ACCA1234567890123456 would be a context credential",
            f"{R} would be a context credential",
        ),
        ("mailto:support%2540example.com", f"mailto:{E}"),
    ],
)
def test_harmless_text_that_the_rules_cannot_tell_from_a_credential(value: str, now: str) -> None:
    assert redact(value) == now


@pytest.mark.timing
@pytest.mark.parametrize(
    "value",
    [
        "password is " + "aB3-" * 50_000,
        "password is " + "aB3 password is " * 20_000,
        "password:" + " " * 100_000 + "x",
        "password is Tr0ub4dor " * 20_000,
        "AKIA" * 100_000,
        "A" * 400_000,
        ":" + "a" * 200 + "%2540" * 20_000,
        ":a%2540b.c" * 20_000,
        "QBT_SID_1=a" + "&b=c" * 50_000,
        ("QBT_SID_1=a&" * 50_000),
        ("QBT_SID_1=a&amp;" * 40_000),
        "QBT_SID_1=a&" + "]" * 400_000,
        "QBT_SID_1=a&" + "&amp;" * 80_000,
        ":a1%2540" * 50_000,
        ":a&" * 100_000,
        ":::[REDACTED-EMAIL]" * 20_000 + "%[REDACTED-IP]",
        ":" * 50_000 + "%[REDACTED-IP]",
        ":" + "a&amp;" * 60_000 + "%2540",
        ":a1%2540" + "1:" * 200_000,
        ":a1%[REDACTED-IP]" * 20_000,
        "password was changed to " * 20_000,
    ],
)
def test_the_time_stays_linear(value: str) -> None:
    start = time.perf_counter()
    rare_forms.apply(value)
    short = time.perf_counter() - start
    start = time.perf_counter()
    rare_forms.apply(value * 4)
    long = time.perf_counter() - start
    assert long < max(short * 12, 0.5)
