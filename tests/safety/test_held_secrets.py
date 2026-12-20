"""Credential values MCParr holds, removed from what it sends back (GHSA-g586-q6f4-wwfc)."""

from __future__ import annotations

import json
import re
from urllib.parse import quote, quote_plus

import anyio
import pytest

from mcparr.kinds.common import message
from mcparr.safety.redact import (
    HELD_MARK,
    REDACTED,
    TRUNCATED,
    HeldSecrets,
    _masked,
    cut_held,
    held_margin,
    holding,
    mark_room,
    redact,
    scrub_held,
    trim_held,
)

# Passwords with no secret shape: the shape-based redactor leaves every one of them.
PLAIN = "correct horse battery"
SHORT = "hunter2"
AWKWARD = 'p<a"ss&w\\ord/é+1'
HEX = "abcdef0123456789abcdef0123456789"


@pytest.mark.parametrize("value", [PLAIN, SHORT, AWKWARD])
def test_the_values_have_no_secret_shape(value: str) -> None:
    assert redact(f"Login failed for user {value}") == f"Login failed for user {value}"


@pytest.mark.parametrize(
    "written",
    [
        AWKWARD,
        json.dumps(AWKWARD)[1:-1],
        json.dumps(AWKWARD, ensure_ascii=False)[1:-1],
        quote(AWKWARD, safe=""),
        quote(AWKWARD),
        quote_plus(AWKWARD, safe=""),
        AWKWARD.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"),
    ],
)
def test_a_held_value_is_removed_in_each_form_an_app_or_the_fence_writes(written: str) -> None:
    held = HeldSecrets([AWKWARD])
    scrubbed = held.scrub(f'OPDS Login failed for user "{written}" from somewhere')
    assert written not in scrubbed
    assert scrubbed == f'OPDS Login failed for user "{REDACTED}" from somewhere'


def test_a_value_with_spaces_is_removed_as_a_form_encodes_it() -> None:
    held = HeldSecrets([PLAIN])
    for written in (quote_plus(PLAIN, safe=""), quote(PLAIN, safe=""), PLAIN):
        assert held.scrub(f"q={written}&x=1") == f"q={REDACTED}&x=1"


def test_a_key_is_removed_in_capitals_and_in_lower_case() -> None:
    held = HeldSecrets([HEX.upper()])
    assert held.scrub(f"key {HEX} and {HEX.upper()}") == f"key {REDACTED} and {REDACTED}"


def test_a_long_value_is_removed_wherever_it_is() -> None:
    held = HeldSecrets([PLAIN])
    assert held.scrub(f"x{PLAIN}y") == f"x{REDACTED}y"


def test_a_short_value_is_removed_only_as_a_whole_word() -> None:
    held = HeldSecrets([SHORT])
    text = f"{SHORT} ({SHORT}) _{SHORT}_ x{SHORT} {SHORT}x é{SHORT}"
    assert held.scrub(text) == f"{REDACTED} ({REDACTED}) _{REDACTED}_ x{SHORT} {SHORT}x é{SHORT}"


def test_a_value_inside_a_longer_one_does_not_leave_the_rest_behind() -> None:
    held = HeldSecrets(["fake-password-0000", "fake-password-0000-and-more"])
    assert held.scrub("a fake-password-0000-and-more b") == f"a {REDACTED} b"


def test_values_with_regex_characters_are_taken_literally() -> None:
    held = HeldSecrets(["a.b*c+d?e(f)[g]{h}|i^j$k"])
    assert held.scrub("a.b*c+d?e(f)[g]{h}|i^j$k") == REDACTED
    assert held.scrub("aXbbbcd") == "aXbbbcd"


def test_no_held_values_change_nothing() -> None:
    for held in (HeldSecrets(()), HeldSecrets(["", ""])):
        assert not held
        assert held.scrub(f"{SHORT} {PLAIN}") == f"{SHORT} {PLAIN}"
        assert not held.appears_in(json.dumps({"a": SHORT}))


def test_a_json_value_is_scrubbed_through_and_through_keys_included() -> None:
    held = HeldSecrets([PLAIN])
    value = {"a": [PLAIN, {PLAIN: f"x {PLAIN}", "n": 3, "t": True, "z": None}], "b": "ok"}
    assert held.appears_in(json.dumps(value))
    assert held.scrub_json(value) == {
        "a": [REDACTED, {REDACTED: f"x {REDACTED}", "n": 3, "t": True, "z": None}],
        "b": "ok",
    }


@pytest.mark.parametrize(
    "written",
    [
        AWKWARD,
        AWKWARD.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"),
        quote(AWKWARD, safe=""),
    ],
)
def test_the_quick_check_sees_a_value_in_json_text_in_every_form(written: str) -> None:
    # A value with a quote or a backslash reads differently inside JSON text; the check must still
    # see it, or the whole answer would go out unscrubbed.
    held = HeldSecrets([AWKWARD])
    assert held.appears_in(json.dumps({"line": f"user {written}"}))
    assert held.appears_in(json.dumps({"line": f"user {written}"}, ensure_ascii=False))
    assert not held.appears_in(json.dumps({"line": "user someone-else"}))


def test_redact_removes_held_values_only_while_holding() -> None:
    held = HeldSecrets([PLAIN])
    assert redact(f"user {PLAIN}") == f"user {PLAIN}"
    with holding(held):
        assert redact(f"user {PLAIN}") == f"user {REDACTED}"
    assert redact(f"user {PLAIN}") == f"user {PLAIN}"


def test_holding_nests_and_restores() -> None:
    outer, inner = HeldSecrets([PLAIN]), HeldSecrets([SHORT])
    with holding(outer):
        with holding(inner):
            assert redact(f"{PLAIN} {SHORT}") == f"{PLAIN} {REDACTED}"
        assert redact(f"{PLAIN} {SHORT}") == f"{REDACTED} {SHORT}"


def test_a_value_is_removed_before_the_text_is_cut() -> None:
    # Cut first, a value across the cut would leave its first characters behind.
    held = HeldSecrets([PLAIN])
    with holding(held):
        redacted = redact("z" * 95 + PLAIN, max_length=100)
        fenced = message("fakearr", "log.line", "z" * 495 + PLAIN)
    assert PLAIN[:5] not in redacted
    assert fenced is not None
    assert PLAIN[:5] not in fenced
    assert REDACTED[:5] in fenced


@pytest.mark.anyio
async def test_holding_reaches_a_worker_thread_and_a_child_task() -> None:
    held = HeldSecrets([PLAIN])
    seen: list[str] = []

    async def child() -> None:
        seen.append(redact(PLAIN))

    with holding(held):
        seen.append(await anyio.to_thread.run_sync(redact, PLAIN))
        async with anyio.create_task_group() as group:
            group.start_soon(child)
    assert seen == [REDACTED, REDACTED]


# --- A cut made before the redactor runs ---------------------------------------------------------


@pytest.mark.parametrize("split", [1, 5, len(PLAIN) - 1])
def test_a_cut_that_would_split_a_held_value_removes_it_whole(split: int) -> None:
    text = "x" * 20 + PLAIN + " and more"
    held = HeldSecrets([PLAIN])
    assert held.cut(text, 20 + split) == "x" * 20 + REDACTED


@pytest.mark.parametrize("limit", [20, 20 + len(PLAIN), 50])
def test_a_cut_at_or_away_from_a_held_value_is_a_plain_cut(limit: int) -> None:
    text = "x" * 20 + PLAIN + " and more" + "y" * 40
    assert HeldSecrets([PLAIN]).cut(text, limit) == text[:limit]


def test_a_cut_sees_a_held_value_in_any_form_and_after_others() -> None:
    encoded = quote(AWKWARD, safe="")
    text = f"{SHORT} then {encoded} end"
    limit = text.index(encoded) + 4
    assert HeldSecrets([SHORT, AWKWARD]).cut(text, limit) == f"{SHORT} then {REDACTED}"


def test_a_short_text_is_not_cut() -> None:
    assert HeldSecrets([PLAIN]).cut(f"a {PLAIN}", 100) == f"a {PLAIN}"
    assert HeldSecrets([]).cut("abcdef", 3) == "abc"


def test_cut_held_and_the_margin_apply_only_while_holding() -> None:
    text = "x" * 10 + PLAIN
    assert (cut_held(text, 12), held_margin()) == (text[:12], 0)
    with holding(HeldSecrets([PLAIN, SHORT])):
        assert cut_held(text, 12) == "x" * 10 + HELD_MARK
        assert held_margin() == len(quote(PLAIN, safe=""))


def test_a_cut_through_two_overlapping_values_leaves_neither() -> None:
    alpha, bravo = "alpha-fake-key", "key-bravo-fake-9"
    text = "pre alpha-fake-key-bravo-fake-9 end"
    limit = text.index("bravo") + 2
    assert HeldSecrets([alpha, bravo]).cut(text, limit) == f"pre {REDACTED}"


@pytest.mark.parametrize(("least", "trimmed"), [(1, True), (6, True), (7, False)])
def test_the_end_of_a_value_is_trimmed_from_the_start(least: int, trimmed: bool) -> None:
    text = PLAIN[-6:] + " and on"
    expected = f"{REDACTED} and on" if trimmed else text
    assert HeldSecrets([PLAIN]).trim_start(text, least=least) == expected


@pytest.mark.parametrize(("least", "trimmed"), [(1, True), (4, True), (5, False)])
def test_the_start_of_a_value_is_trimmed_from_the_end(least: int, trimmed: bool) -> None:
    text = "and then " + HEX[:4]
    expected = f"and then {REDACTED}" if trimmed else text
    assert HeldSecrets([HEX]).trim_end(text, least=least) == expected


def test_a_trim_takes_the_longest_part_in_any_form_and_never_a_whole_value() -> None:
    held = HeldSecrets([AWKWARD, PLAIN])
    encoded = quote(AWKWARD, safe="")
    assert held.trim_start(encoded[3:] + " x", least=3) == f"{REDACTED} x"
    assert held.trim_end("x " + encoded[:-3], least=3) == f"x {REDACTED}"
    # A whole value at the edge goes whole, never bitten into.
    assert held.trim_start(PLAIN + " x", least=3) == f"{REDACTED} x"
    assert held.trim_end("x " + PLAIN, least=3) == f"x {REDACTED}"
    assert HeldSecrets([]).trim_end("x " + PLAIN[:5], least=1) == "x " + PLAIN[:5]


def test_trim_held_applies_only_while_holding() -> None:
    text = PLAIN[-6:] + " mid " + PLAIN[:6]
    assert trim_held(text, start=True, end=True) == text
    with holding(HeldSecrets([PLAIN])):
        assert trim_held(text, start=True) == f"{HELD_MARK} mid {PLAIN[:6]}"
        assert trim_held(text, end=True, least=6) == f"{PLAIN[-6:]} mid {HELD_MARK}"
        assert trim_held(text, start=True, end=True) == f"{HELD_MARK} mid {HELD_MARK}"


def test_a_value_that_does_not_cross_the_cut_hides_none_that_does() -> None:
    # The first value found ends before the cut; one that starts inside it crosses the cut.
    alpha, bravo = "fake-alpha-key1", "key1-bravo-fake-value-22"
    text = "pre fake-alpha-key1-bravo-fake-value-22 end"
    assert HeldSecrets([alpha, bravo]).cut(text, text.index("bravo") + 6) == f"pre {REDACTED}"


def test_a_trim_reaches_past_the_unreadable_bytes_of_a_cut_character() -> None:
    held = HeldSecrets(["fakeSecrÿtPässwörd0"])
    assert held.trim_end("x fakeSecr\ufffd", least=1) == f"x {REDACTED}"
    assert held.trim_start("\ufffd\ufffdtPässwörd0 x", least=3) == f"{REDACTED} x"
    # Unreadable bytes with no part of a value beside them stay as they are.
    assert held.trim_end("x abc\ufffd", least=1) == "x abc\ufffd"
    assert held.trim_start("\ufffdzzz x", least=3) == "\ufffdzzz x"


def test_scrub_held_applies_only_while_holding() -> None:
    assert scrub_held(f"a {PLAIN} b") == f"a {PLAIN} b"
    with holding(HeldSecrets([PLAIN])):
        assert scrub_held(f"a {PLAIN} b") == f"a {HELD_MARK} b"


def test_a_whole_value_at_an_edge_is_never_bitten_into_by_another() -> None:
    # The cut fell at the end of a whole value, and another held form starts with its last
    # character (here its own lower case): only the whole value goes, nothing of it stays.
    value = "Zq7-fake-pass-0000Z"
    held = HeldSecrets([value, "0fake0api0key0000000"])
    assert held.trim_end(f"x {value}", least=1) == f"x {REDACTED}"
    # A line that starts with a whole value, where another ends with its first 3 characters.
    held = HeldSecrets(["fake-api-key-zz-0001", "user-xx-fak"])
    assert held.trim_start("fake-api-key-zz-0001 end", least=3) == f"{REDACTED} end"


# --- Values inside or over one another (a user name in a password) -------------------------------

USER, PASSWORD = "fakeuser", "Qx9-fakeuser-Winter2025-fake"


@pytest.mark.parametrize(
    ("spans", "expected"),
    [
        ([], "abcdefghij"),
        ([(2, 4)], f"ab{REDACTED}efghij"),
        ([(2, 4), (6, 8)], f"ab{REDACTED}ef{REDACTED}ij"),
        ([(6, 8), (2, 4), (3, 7)], f"ab{REDACTED}ij"),  # overlapping, in any order
        ([(0, 2), (2, 5)], f"{REDACTED}fghij"),  # touching: one marker
        ([(0, 10), (3, 4)], REDACTED),
    ],
)
def test_overlapping_or_touching_spans_are_hidden_by_one_marker(
    spans: list[tuple[int, int]], expected: str
) -> None:
    assert _masked("abcdefghij", spans) == expected


def test_a_value_written_over_the_end_of_another_is_hidden_whole() -> None:
    held = HeldSecrets(["zzzz-fake-user-abcd", "abcd-fake-key-0000-tail"])
    assert held.scrub("x zzzz-fake-user-abcd-fake-key-0000-tail y") == f"x {REDACTED} y"


def test_a_value_inside_another_is_hidden_with_it() -> None:
    assert HeldSecrets([USER, PASSWORD]).scrub(f"a {PASSWORD} b {USER} c") == (
        f"a {REDACTED} b {REDACTED} c"
    )


@pytest.mark.parametrize(
    ("held", "text", "expected"),
    [
        ([USER, PASSWORD], "9-fakeuser-Winter2025-fake more", f"{REDACTED} more"),
        (["admin", "admin.Tr0ub4dor-fake"], "in.Tr0ub4dor-fake x", f"{REDACTED} x"),
        (["FakeUser01", "fakeuser01!Fake-Pass-0000"], "01!Fake-Pass-0000 x", f"{REDACTED} x"),
        (
            ["zzzz-fake-user-abcd", "abcd-fake-key-0000-tail"],
            "user-abcd-fake-key-0000-tail y",
            f"{REDACTED} y",
        ),
    ],
)
def test_the_end_of_a_value_with_another_in_it_is_trimmed_whole(
    held: list[str], text: str, expected: str
) -> None:
    assert HeldSecrets(held).trim_start(text, least=3) == expected


@pytest.mark.parametrize(
    ("held", "text", "expected"),
    [
        ([USER, PASSWORD], "x Qx9-fakeuser-Win", f"x {REDACTED}"),
        (["fakeuser", "fakeuser-Summer2024-fake!"], "x fakeuser-Summer", f"x {REDACTED}"),
        (["admin", "admin.Tr0ub4dor-fake"], "x admin.Tr0ub4", f"x {REDACTED}"),
        (["FakeUser01", "fakeuser01!Fake-Pass-0000"], "x fakeuser01!Fake-Pa", f"x {REDACTED}"),
        (
            ["abcd-fake-key-0000-tail", "zzzz-fake-user-abcd"],
            "log: zzzz-fake-user-abcd-fake-ke",
            f"log: {REDACTED}",
        ),
    ],
)
def test_the_start_of_a_value_with_another_in_it_is_trimmed_whole(
    held: list[str], text: str, expected: str
) -> None:
    assert HeldSecrets(held).trim_end(text, least=1) == expected


# --- The mark a held value has until redaction ends ---------------------------------------------


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        # The shapes around a held value are still seen, and masked whole.
        ("mail jdoe@smith-family.example now", "mail [REDACTED-EMAIL] now"),
        ("mail alice@jdoe.example now", "mail [REDACTED-EMAIL] now"),
        ("Authorization: Bearer jdoe.Xk9fakeTok3n-0000", "Authorization: [REDACTED]"),
        ("x Bearer jdoe.Xk9fakeTok3n-0000", f"x Bearer {REDACTED}"),
        # A held value as a key still masks what follows it, as the marker always did.
        ("jdoe = sekrit-value", f"{REDACTED} = {REDACTED}"),
        ("just jdoe here", f"just {REDACTED} here"),
        # URL user information, with the held value as the user name or the password.
        ("get https://jdoe:pw@203.0.113.5/x", "get https://[REDACTED]@[REDACTED-IP]/x"),
        ("get https://bob:jdoe@host.example/x", "get https://[REDACTED]@host.example/x"),
    ],
)
def test_a_held_value_is_masked_with_the_shape_it_stands_in(text: str, expected: str) -> None:
    with holding(HeldSecrets(["jdoe"])):
        assert redact(text) == expected


def test_a_cut_through_a_held_values_mark_keeps_it_whole() -> None:
    text = "x " * 48 + PLAIN + " tail"
    for limit in range(97, 96 + len(HELD_MARK)):  # each cut inside the mark
        with holding(HeldSecrets([PLAIN])):
            shown = redact(text, max_length=limit)
        assert shown == "x " * 48 + f"{REDACTED}{TRUNCATED}"


def test_a_mark_is_never_left_in_redacted_text() -> None:
    # From a kind's own step, or written by a service: it is never returned as it is.
    assert redact(f"x {HELD_MARK} y {HELD_MARK}") == f"x {REDACTED} y {REDACTED}"


def test_trim_start_takes_the_longest_end_of_any_value() -> None:
    held = HeldSecrets(["QQQQQQQQQQQQQQQQQQQQ-abc", "pp-abc-zz-fake-secret"])
    assert held.trim_start("-abc-zz-fake-secret more", least=3) == f"{REDACTED} more"


# The random-looking strings below are generated test shapes, not credentials.
@pytest.mark.parametrize(
    "token",
    [
        "rB5v1dMIZgCtqpRZFAUq",
        # Random only without the joint, which adds length and no change of class.
        "QFrGix53CVBGKRKBZBqsI",
        "DDurvUYbwuyJMITTMLHY9YFahOX4YA26zpqt",
    ],
)
@pytest.mark.parametrize("joint", ["", "-", "_"])
def test_a_random_token_beside_a_held_value_is_still_masked(token: str, joint: str) -> None:
    # The mark's letters would make the run look less random than what it stands in for.
    assert redact(f"id {token} x") == f"id {REDACTED} x"
    with holding(HeldSecrets(["fakeuser01"])):
        assert redact(f"id fakeuser01{joint}{token} x") == f"id {REDACTED} x"


@pytest.mark.parametrize(
    "run",
    [
        "fakeuser01-aB3dE5gH7j",  # the random part alone is shorter than a token
        "fakeuser01____rB5v1dMIZgCtqpRZFAU",
        "aB3dE5gH7jfakeuser01kL9mN1pQ3r",
        # Random only as a whole: letters on one side of the value, digits on the other.
        "QxZrTbWkMnPvLsYt_fakeuser01_1734393600",
        "XyZwVuTsRqPoNmLk-fakeuser01-1234567890",
    ],
)
def test_a_run_main_takes_for_a_token_is_masked_whole_with_a_held_value_in_it(run: str) -> None:
    assert redact(f"id {run} x") == f"id {REDACTED} x"
    with holding(HeldSecrets(["fakeuser01"])):
        assert redact(f"id {run} x") == f"id {REDACTED} x"


def test_a_random_part_beside_a_held_value_is_judged_on_its_own() -> None:
    # Main reads the words after it as part of one run, too plain to mask; split off by the held
    # value, the random part is masked, with the rest of the run.
    with holding(HeldSecrets(["fakeuser01"])):
        shown = redact("id rB5v1dMIZgCtqpRZFAUqfakeuser01_backup_folder_name_here x")
    assert shown == f"id {REDACTED} x"


def test_url_user_information_at_its_length_limit_is_masked_whole() -> None:
    text = "get https://jdoe-" + "x" * 248 + ":pw@host.example/x"  # 256 characters
    expected = "get https://[REDACTED]@host.example/x"
    assert redact(text) == expected
    with holding(HeldSecrets(["jdoe"])):
        assert redact(text) == expected


def test_words_beside_a_held_value_are_not_taken_for_a_token() -> None:
    with holding(HeldSecrets(["fakeuser01"])):
        assert redact("user fakeuser01_backup_folder_name x") == (
            f"user {REDACTED}_backup_folder_name x"
        )


@pytest.mark.parametrize(
    "text",
    [
        "mail jdoe." + "x" * 59 + "@example.org now",  # a local part of 64
        "mail bob@jdoe-" + "x" * 58 + ".example now",  # a domain label of 63
    ],
)
def test_an_email_at_its_length_limit_is_masked_whole_with_a_held_value_in_it(text: str) -> None:
    assert redact(text) == "mail [REDACTED-EMAIL] now"
    with holding(HeldSecrets(["jdoe"])):
        assert redact(text) == "mail [REDACTED-EMAIL] now"


@pytest.mark.parametrize("token", ["xyzabcs3cr3tfake", "s3cr3tfakeqwertyu"])
def test_a_bearer_token_whose_digits_are_all_in_a_held_value_is_masked_whole(token: str) -> None:
    assert redact(f"sent Bearer {token} now") == f"sent Bearer {REDACTED} now"
    with holding(HeldSecrets(["s3cr3tfake"])):
        assert redact(f"sent Bearer {token} now") == f"sent Bearer {REDACTED} now"


def test_a_bearer_email_whose_local_part_is_held_is_masked_as_an_email() -> None:
    text = "rejected Bearer jdoe@smith-family.example for /api"
    expected = "rejected Bearer [REDACTED-EMAIL] for /api"
    assert redact(text) == expected
    with holding(HeldSecrets(["jdoe"])):
        assert redact(text) == expected


@pytest.mark.parametrize(
    ("part", "fits"),
    [
        ("abc", True),
        ("abcd", False),  # a part with no mark keeps its limit
        (f"ab{HELD_MARK}c", True),  # one with a mark has room for it
        (f"ab{HELD_MARK}cd", False),
    ],
)
def test_mark_room_widens_a_limit_only_for_a_part_with_a_mark(part: str, fits: bool) -> None:
    assert (re.fullmatch(mark_room("a-z", 1, 3), part) is not None) is fits


def test_a_long_label_with_no_held_value_in_it_is_cut_where_main_cuts_it() -> None:
    # A label past 63 characters ends the address there, held value elsewhere in the line or not.
    text = "mail a@" + "x" * 70 + ".example jdoe now"
    with holding(HeldSecrets(["jdoe"])):
        held = redact(text)
    assert held == redact(text).replace(" jdoe ", f" {REDACTED} ")


def test_a_run_with_no_held_value_in_it_is_judged_as_it_stands() -> None:
    # Its "-" and "_" count, as they always have: only a part beside a mark is judged without them.
    run = "_" * 35 + "Ab1_"
    with holding(HeldSecrets(["fakeuser01"])):
        assert redact(f"x {run} y") == f"x {run} y"


_HEX40 = "e135ecade5677cfabef16571bcea3946d3b7abcf"


_NESTED_TRACKER = (
    "peer 198.51.100.1 = https://t.example/announce?next=https://cdn.example/dl?id=7"
    "&u=jsmith&p=Summer2026 end"
)


@pytest.mark.parametrize(
    ("text", "held", "gone"),
    [
        # A held value's mark is no edge for a hex run, which would split a longer run around
        # the mark and leave its tail too short to read as a token (#212 review).
        (f"id hunter22{_HEX40}-Xk9Qw8Rt2Lp5Mn3Z failed", ["hunter22"], "Xk9Qw8Rt2Lp5Mn3Z"),
        (f"sig {_HEX40}hunter22adminpw", ["hunter22", "adminpw"], "adminpw"),
        # A hex run beside a held value is masked, with the value.
        ("key hunter22" + "deadbeef0123" * 4 + " end", ["hunter22"], "deadbeef"),
        # An IPv6 address beside a held value is masked.
        ("addr hunter22fe80::1 end", ["hunter22"], "fe80"),
        # A Bearer value after a held value is masked.
        ("x hunter22Bearer abc.def1-ghi2 y", ["hunter22"], "abc.def1"),
        # Not into an "@": the address is masked whole.
        ("x hunter22Bearer abcdefg1@example.com y", ["hunter22"], "example.com"),
        # A value after "=" that follows a masked address.
        ("hunter22 a@b.example.org = s3cretvalue", ["hunter22"], "s3cretvalue"),
        # A mark is no edge for a run around an IPv6 address either: the run is judged whole.
        ("pass hunter22::abcd-Xk9Qw8Rt2Lp5Mn3ZQ failed", ["hunter22"], "Xk9Qw8Rt2Lp5Mn3ZQ"),
        ("pass hunter22::1%eth0Xk9Qw8Rt2Lp5_Mn3ZQ8 failed", ["hunter22"], "Mn3ZQ8"),
        ("x 1y12Chunter222001:db8::7 y", ["hunter22"], "1y12C"),
        # A Bearer value after a mark does not take in the next "Bearer", so its value is masked.
        ("hunter22Bearer abc1+Bearer Y0Z.c=/+19aZ+1YZ/Z-+9ZZC", ["hunter22"], "Y0Z.c"),
        # Nor does a Bearer value that runs into a mark (#212 review, round 4).
        (
            "failed Bearer bobhunter22/Bearer abc123tokenXYZ rejected",
            ["hunter22"],
            "abc123tokenXYZ",
        ),
        # A Bearer value that runs into a mark before a "Bearer =" goes on, as it would without
        # the mark, so the after-marker pass masks what follows.
        ("Bearer\tab1/hunter22Bearer =abc1bZ09xyz9/c9X1 end", ["hunter22"], "bZ09"),
        # A "Bearer =" after a mark is left to the after-marker pass, which masks the whole value.
        ("k9X2mQ7vZp4deadbeefBearer =abc12345:hunter2pass!word end", ["deadbeef"], "hunter2pass"),
        # A label may start with "-": the address is still masked whole, not cut at its "@".
        ("x hunter22Bearer abcdefg1@lab.-y.example z", ["hunter22"], "lab.-y"),
        # An address that a mark let run on into the next one leaves no part of the next.
        ("to a@b.example.orghunter22-c@example.com now", ["hunter22"], "example.com"),
        # A value after a marker's "=" is masked even when the value before that marker took the
        # marker in with it (#212 review, round 5).
        (
            "mail hunter223a0b4e671398d19e361c4769904c76a4b09pass=!x[REDACTED] = deadbeef",
            ["hunter22"],
            "deadbeef",
        ),
        # A value after a marker's "=" stops before a tracker URL nested in it, which is then
        # masked whole (#212 review, round 6).
        (f"hunter22{_NESTED_TRACKER}", ["hunter22"], "jsmith"),
        (_NESTED_TRACKER.replace("peer ", "peer hunter22"), ["hunter22"], "jsmith"),
        (_NESTED_TRACKER.replace(" end", "hunter22 end"), ["hunter22"], "Summer2026"),
        (
            "hunter22 apikey=k = https://t.example/announce?u=https://inner.example/a&u=jsmith",
            ["hunter22"],
            "jsmith",
        ),
    ],
)
def test_a_held_value_leaves_no_run_beside_it_showing(
    text: str, held: list[str], gone: str
) -> None:
    with holding(HeldSecrets(held)):
        found = redact(text)
    assert gone not in found
    assert "zqmcparr" not in found
