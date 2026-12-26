"""One of MCParr's own bearer tokens, ``mcp_<id>_<43 characters>``, is hidden by its prefix (#464).

The values are made up the way ``make_token`` makes them. The token pass alone left about
1 in 100 showing in plain text. A token made before tokens had names has no prefix and is 43
plain characters: it is not told apart here, and a test says so.
"""

from __future__ import annotations

import random
import secrets
import string

import pytest

from mcparr.kinds.common import text as fenced
from mcparr.safety import redact as module
from mcparr.safety.masker import mask_for_log
from mcparr.safety.redact import redact

RNG = random.Random(464)  # noqa: S311 - made-up values
ID_ALPHABET = string.ascii_lowercase + string.digits
BODY_ALPHABET = string.ascii_letters + string.digits + "_-"


def made_up() -> str:
    token_id = "".join(RNG.choice(ID_ALPHABET) for _ in range(8))
    return f"mcp_{token_id}_" + "".join(RNG.choice(BODY_ALPHABET) for _ in range(43))


VALUES = [made_up() for _ in range(4000)]
FORMS = [
    "{}",
    "got {} here",
    "Authorization: Bearer {}",
    "GET https://host.example/x?k={} 200",
    '{{"token": "{}", "id": 5}}',
    "(\"{}\"), '{}'",
    "line one\n{}\nline three",
    "{}{}",
]


def test_the_values_are_not_all_found_by_the_other_passes() -> None:
    # The reason for the rule: with the prefix pass taken out, some of these show.
    bare = [v for v in VALUES if module._token_pass(f"got {v} here") == f"got {v} here"]
    assert len(bare) > 10


@pytest.mark.parametrize("form", FORMS)
def test_no_made_up_value_shows_in_any_form(form: str) -> None:
    for value in VALUES:
        shown = redact(form.replace("{}", value))
        assert value[13:23] not in shown, form
        assert value[-10:] not in shown, form
        assert value[:12] not in shown, form


@pytest.mark.parametrize("form", FORMS[:4])
def test_the_log_masker_hides_them_too(form: str) -> None:
    for value in VALUES[:1500]:
        shown = mask_for_log(form.replace("{}", value))
        assert value[13:23] not in shown, form
        assert value[-10:] not in shown, form


def test_a_value_the_real_maker_made_is_hidden() -> None:
    for _ in range(300):
        value = f"mcp_{secrets.choice(ID_ALPHABET) * 8}_{secrets.token_urlsafe(32)}"
        assert redact(f"got {value} here") == "got [REDACTED] here"


def test_a_value_cut_in_the_middle_leaves_no_piece_of_its_secret_part() -> None:
    for value in VALUES[:300]:
        for end in range(len("GET ") + 4, len(value) + 5, 3):
            shown = redact("GET " + value + " tail", max_length=end)
            assert value[13:19] not in shown, (end, shown)


@pytest.mark.parametrize("start", range(0, 540, 11))
def test_a_cut_of_a_fenced_text_leaves_no_piece(start: int) -> None:
    for value in VALUES[:40]:
        line = "x" * start + " " + value + " " + "y" * 30
        shown = fenced("docker", "log.line", line, max_length=500) or ""
        assert value[13:19] not in shown
        assert value[-6:] not in shown


def test_an_edge_value_is_hidden_whole() -> None:
    # A body of only lower-case letters, digits and underscores is not a value by this rule (see
    # the file-name test): a made value is such a body with probability about 6 in 10**11.
    for body in ("-" + "a" * 42, "A" + "_" * 42, "a" * 42 + "-", "-" * 43):
        assert redact(f"k=mcp_abcd1234_{body}.") == "k=[REDACTED]."


@pytest.mark.parametrize(
    "text",
    [
        "mcp_server_is_a_name",
        "mcp_abcd1234_short",
        "xmcp_abcd1234_" + "z" * 43,
        "mcp_ABCD1234_" + "z" * 43,
        "mcp_abcd123_" + "z" * 43,
        "the mcp_transport_setting_is_documented",
    ],
)
def test_what_is_not_such_a_value_is_left_alone(text: str) -> None:
    assert redact(text) == text


def test_a_token_with_no_prefix_is_not_told_apart_by_this_rule() -> None:
    # Said so, not hidden: 43 plain characters are only found where another pass finds them.
    assert module._MCP_TOKEN.search("got " + "a" * 43 + " here") is None


@pytest.mark.parametrize(
    "before", ["%20", "%3D", "%2F", "%0A", "token%3D", "a%22", "%7B%22k%22%3A%22"]
)
def test_a_value_right_after_a_percent_escape_is_hidden(before: str) -> None:
    # The escape's last character is a digit or a letter, and was taken for part of a word.
    for value in VALUES:
        shown = redact(f"GET /x?q={before}{value}&y=1")
        assert value[13:23] not in shown, before
        assert value[-10:] not in shown, before
        assert value[:12] not in shown, before


def test_a_file_name_that_starts_like_a_token_is_left_alone() -> None:
    for name in (
        "mcp_settings_backup_20241201_final.json",
        "see mcp_settings_backup_20241201_final.json here",
        "mcp_settings_export_of_the_whole_stack.txt",
    ):
        assert redact(name) == name


def test_the_capital_or_dash_rule_hides_every_one_of_100000_made_up_values() -> None:
    # Measured: the rule alone, with no other pass, on values made the way ``make_token``
    # makes them.
    rng = random.Random(100_000)  # noqa: S311 - made-up values
    shown = 0
    for _ in range(100_000):
        token_id = "".join(rng.choice(ID_ALPHABET) for _ in range(8))
        value = f"mcp_{token_id}_" + "".join(rng.choice(BODY_ALPHABET) for _ in range(43))
        if module._MCP_TOKEN.sub("[x]", f"got {value} here") != "got [x] here":
            shown += 1
    assert shown == 0


def test_a_value_cut_short_without_a_marker_still_needs_its_capital_or_dash() -> None:
    # 20 or more characters of all lower-case letters and digits is a word, not a value.
    assert (
        redact("mcp_k3m9q2xa_abcdefghijklmnopqrstuvwxyz")
        == "mcp_k3m9q2xa_abcdefghijklmnopqrstuvwxyz"
    )
    assert "[REDACTED]" in redact("mcp_k3m9q2xa_abcdefghijklmnopqrsT")
    assert "[REDACTED]" in redact("mcp_k3m9q2xa_abcdefghijklmnopqrs-")
