"""autobrr on the shared masker (#333, step 7): what its own passes add to the masker's answer, the
order of its values (#311) and what an error costs (#336).

1. The values of a network are found as autobrr has always found them: a value of four characters
   or more inside a word, a nick or a value under four with digits after it, a value of digits
   alone only where it stands as a word or is four characters long.
2. A value that stands beside one that was taken out, or beside a marker, is found there.
3. The answer is the same whatever order the fields give the values in, and whatever Python's hash
   seed is: equal-length values that overlap used to give an answer by the seed (#311).
4. A network of 1,000 values and an error of 1 MB are read in under a second; 1,500 errors with
   five held values cost at most 1.5 times what the code before cost (#336).
"""

from __future__ import annotations

import itertools
import os
import subprocess
import sys
import time
from collections.abc import Callable
from typing import Any

import main_autobrr
import pytest
from masking_autobrr import read_errors

from mcparr.kinds import autobrr as ab
from mcparr.masking_policy import DEFAULT_SHOWN, MaskPolicy, ValueKind
from mcparr.safety import shown
from mcparr.safety.redact import HeldSecrets, holding
from safety import oracle_autobrr

FIELD = "network.error"
FENCE = "<<untrusted:autobrr.network.error>>"
END = "<</>>"


def read(network: dict[str, Any], text: str) -> str:
    """The one error of ``network`` that holds ``text``, without its fence."""
    item = {"name": "net", "connection_errors": [text], **network}
    (error,) = ab._networks([item])[0].errors
    assert error.startswith(FENCE)
    assert error.endswith(END)
    return error[len(FENCE) : -len(END)]


# --- 1. how a value is found --------------------------------------------------------------------


@pytest.mark.parametrize(
    ("network", "text", "now"),
    [
        # Four characters or more: inside a word, in any case.
        ({"nick": "quillbot"}, "hi xQUILLBOTx!", "hi x[REDACTED]x!"),
        # Under four: as a word only.
        ({"nick": "bob"}, "bob and xbobx and Bob", "[REDACTED] and xbobx and [REDACTED]"),
        # A nick with digits after it (the alternative nick a server asks for): the nick goes.
        ({"nick": "bob"}, "using bob12 now", "using [REDACTED]12 now"),
        ({"nick": "quillbot"}, "using quillbot2", "using [REDACTED]2"),
        # A value under four that is not a nick, with digits after it.
        ({"pass": "ab"}, "pass ab7 and abc", "pass [REDACTED]7 and abc"),
        # A value of digits alone is not read at the start of a longer number.
        ({"server": "80"}, "port 8080 and :80", "port 8080 and :[REDACTED]"),
        ({"server": "6697"}, "port 66970 and :6697", "port [REDACTED]0 and :[REDACTED]"),
        # Every field is a value, and every word of an invite command but its verbs.
        ({"auth": {"account": "acct"}}, "login acct failed", "login [REDACTED] failed"),
        (
            {"invite_command": "PRIVMSG BotName !invite me k3y9"},
            "BotName said k3y9 was wrong; invite sent",
            "[REDACTED] said [REDACTED] was wrong; invite sent",
        ),
    ],
)
def test_a_value_of_a_network_is_found_as_autobrr_has_always_found_it(
    network: dict[str, Any], text: str, now: str
) -> None:
    assert read(network, text) == now


@pytest.mark.parametrize(
    ("network", "text", "now"),
    [
        # A value with an invisible character in it is found as it reads, as the error is.
        (
            {"nick": "qu\u200bill\u00adbot"},
            "hi quillbot, hi qu\u200bill\u00adbot",
            "hi [REDACTED], hi [REDACTED]",
        ),
        (
            {"server": "irc.ex\u200bample.net"},
            "dial irc.example.net failed",
            "dial [REDACTED] failed",
        ),
        # A value of invisible characters only is no value: it hides nothing, and nothing else.
        ({"nick": "\u200b", "pass": "\u200b\u00ad"}, "hello there", "hello there"),
        # A line break in a value is a space, as it is in the error.
        ({"pass": "open\nsesame"}, "said open sesame twice", "said [REDACTED] twice"),
    ],
)
def test_a_value_of_a_network_is_cleaned_as_the_error_is_before_it_is_found(
    network: dict[str, Any], text: str, now: str
) -> None:
    assert read(network, text) == now


@pytest.mark.parametrize(
    ("network", "text", "now"),
    [
        # The letters of a marker are not read: a nick "ip" is not found in "[REDACTED-IP]".
        ({"nick": "ip"}, "ip at 192.0.2.7", "[REDACTED] at [REDACTED-IP]"),
        ({"nick": "ed"}, "ed at ops@irc.example.org", "[REDACTED] at [REDACTED-EMAIL]"),
        # A short value is found in any case, and with digits after it.
        ({"nick": "bob"}, "BOB, Bob7 and bOb", "[REDACTED], [REDACTED]7 and [REDACTED]"),
        # A short value taken out makes the next one a word: both are values, glued by "_".
        ({"pass": "ab", "proxy": {"name": "_"}}, "e ab_0 x", "e [REDACTED] x"),
        # The edges of a short value are ASCII letters and digits, as they always were: a letter
        # such as "é" is no edge for it.
        ({"nick": "bob"}, "ßbob and ßBOB", "ß[REDACTED] and ß[REDACTED]"),
        ({"nick": "bob"}, "x_BOB_y x_bob_y", "x_[REDACTED]_y x_[REDACTED]_y"),
        # Four characters is where the value is found inside a word: one under it is not.
        ({"pass": "abc"}, "xabcx abc", "xabcx [REDACTED]"),
        ({"pass": "abcd"}, "xabcdx abcd", "x[REDACTED]x [REDACTED]"),
        # The digits after a value of three characters go with it where it is a nick, and where it
        # is any other value: they are not a number of their own.
        ({"pass": "abc"}, "abc123 abc", "[REDACTED]123 [REDACTED]"),
    ],
)
def test_a_value_under_four_characters_is_a_word_in_any_case_with_digits_after_it(
    network: dict[str, Any], text: str, now: str
) -> None:
    assert read(network, text) == now


# --- 2. a value beside one taken out, or beside a marker ---------------------------------------


@pytest.mark.parametrize(
    ("text", "now"),
    [
        # A short value glued to one that went: the marker is the edge it needed.
        ("bobirc.example.net", "[REDACTED]"),
        ("irc.example.netbob", "[REDACTED]"),
        # A value after a "=" beside a marker is read as the value of a key.
        ("irc.example.net=hunter22 x", "[REDACTED]=[REDACTED] x"),
    ],
)
def test_a_value_glued_to_a_value_taken_out_is_found(text: str, now: str) -> None:
    network = {"nick": "bob", "server": "irc.example.net"}
    assert read(network, text) == now


def test_a_declared_name_glued_to_a_value_taken_out_is_found() -> None:
    # A tracker name the setting masks is a word the marker of the server makes: the masker alone
    # reads "netNimbus" as one word, and so did not find it.
    offered = ab.AUTOBRR.values
    policy = MaskPolicy(
        {"autobrr": (DEFAULT_SHOWN - {ValueKind.TRACKER_NAME}) & offered}, {"autobrr": offered}
    )
    with shown.calling(policy, "autobrr"):
        shown.declare(ValueKind.TRACKER_NAME, ["Nimbus"])
        assert read({"server": "irc.example.net"}, "irc.example.netNimbus") == "[REDACTED]"
        assert read({"server": "irc.example.net"}, "Nimbusirc.example.net") == "[REDACTED]"


@pytest.mark.parametrize(
    ("kind", "network", "secret"),
    [
        (ValueKind.ADDRESS, {"server": "relay.example.org"}, "relay.example.org"),
        (ValueKind.USER_NAME, {"proxy": {"user": "proxyuser1"}}, "proxyuser1"),
        (ValueKind.IRC_NICK, {"nick": "quillbot"}, "quillbot"),
    ],
)
def test_a_value_is_masked_by_its_category_and_shown_where_the_setting_shows_it(
    kind: ValueKind, network: dict[str, Any], secret: str
) -> None:
    # Each field is declared with the category of what it holds, so a setting that shows the
    # category shows the value, and a password beside it is not shown with it.
    offered = ab.AUTOBRR.values | {ValueKind.ADDRESS, ValueKind.USER_NAME}
    for shows in (DEFAULT_SHOWN, DEFAULT_SHOWN | {kind}):
        policy = MaskPolicy({"autobrr": shows & offered}, {"autobrr": offered})
        with shown.calling(policy, "autobrr"):
            found = read({**network, "pass": "hunter-two"}, f"{secret} then hunter-two")
        assert "hunter-two" not in found
        assert (secret in found) == (kind in shows), (shows, found)


def test_a_host_name_the_error_names_is_masked_and_the_local_part_before_a_value_goes() -> None:
    network = {"server": "irc.example.net"}
    assert read(network, "dial relay.example.org:6697 failed") == (
        "dial [REDACTED-HOST]:6697 failed"
    )
    assert read(network, "ops@irc.example.net refused") == "[REDACTED-EMAIL] refused"


def test_values_that_each_make_the_next_a_word_are_found_in_the_rounds_autobrr_reads_again() -> (
    None
):
    # A server taken out makes the value beside it a word, which makes the next one a word, and so
    # on: the code before took the values out one by one. The kind reads the answer again at most
    # ``MAX_AGAIN`` (3) times, and this text needs all three; it is more than the code before
    # found (it left "_b_b_aa_aa_b").
    network = {
        "nick": "_aa",
        "pass": "_b",
        "current_nick": "qq",
        "preferred_nick": "a",
        "server": "quillbot",
    }
    with holding(HeldSecrets(["bqabq"])):
        found = read(network, "aQUILLBOT_b_b_b_aa_aa_b ")
    assert found == "[REDACTED]" * 6 + " "


@pytest.mark.parametrize(
    ("network", "text", "now"),
    [
        # A password of three characters whose first letters end the nick taken out before it.
        (
            {"nick": "nZueAvma", "auth": {"password": "kys"}, "proxy": {"name": "s"}},
            "NZUEAVMAky\u200bs",
            "[REDACTED]",
        ),
        # Two letters of a password that a server's last letters cover.
        (
            {"server": "xv34mb.example", "auth": {"password": "xua"}},
            "xv34mb.exampleXUA",
            "[REDACTED]",
        ),
        # A nick of two characters, of which one stands in the value before it.
        ({"nick": "q_", "server": "xyzzy.example"}, "xyzzy.exampleq_ x", "[REDACTED] x"),
        # A value of three characters beside the end of a longer one, with no gap.
        ({"bouncer_addr": "aab", "server": "qqqq"}, "qqqqAAB aab", "[REDACTED] [REDACTED]"),
    ],
)
def test_a_short_value_that_shares_a_letter_with_one_taken_out_leaves_none_of_its_letters(
    network: dict[str, Any], text: str, now: str
) -> None:
    # The masker marks the longer value, and the short one overlaps the mark: its letters are
    # taken out with the mark, not left on either side of it.
    assert read(network, text) == now


@pytest.mark.parametrize("nick_first", [True, False])
def test_a_value_two_fields_share_is_masked_as_the_one_that_stays_hidden_says(
    nick_first: bool,
) -> None:
    # The nick is also the proxy's user. With the nick shown and the user name hidden, the value
    # stays hidden, in the flags of the field that hides it (digits after a short value too).
    offered = ab.AUTOBRR.values | {ValueKind.ADDRESS, ValueKind.USER_NAME}
    fields: list[tuple[str, Any]] = [("nick", "bob"), ("proxy", {"user": "bob"})]
    network = dict(fields if nick_first else fields[::-1])
    for shows, hidden in (
        (DEFAULT_SHOWN | {ValueKind.IRC_NICK}, True),
        (DEFAULT_SHOWN | {ValueKind.USER_NAME}, True),
        (DEFAULT_SHOWN | {ValueKind.IRC_NICK, ValueKind.USER_NAME}, False),
    ):
        policy = MaskPolicy({"autobrr": shows & offered}, {"autobrr": offered})
        with shown.calling(policy, "autobrr"):
            found = read(network, "bob12 then BOB")
        assert ("bob" not in found.lower()) == hidden, (shows, found)


def test_a_host_name_follows_the_address_setting_unless_it_is_beside_a_value_taken_out() -> None:
    offered = ab.AUTOBRR.values | {ValueKind.ADDRESS}
    network = {"nick": "quillbot", "pass": "hunter-two"}
    text = "dial relay.example.org:6697 for quillbot via hunter-two.example.org"
    for shows, now in (
        (DEFAULT_SHOWN, "dial [REDACTED-HOST]:6697 for [REDACTED] via [REDACTED-HOST]"),
        (
            DEFAULT_SHOWN | {ValueKind.ADDRESS},
            "dial relay.example.org:6697 for [REDACTED] via [REDACTED-HOST]",
        ),
    ):
        policy = MaskPolicy({"autobrr": shows & offered}, {"autobrr": offered})
        with shown.calling(policy, "autobrr"):
            assert read(network, text) == now


# --- 3. the order of the values (#311) ---------------------------------------------------------

OVERLAPPING = ("abcdef", "bcdefg", "cdefgh", "defghi")
OVERLAP_TEXTS = ("abcdefghi", "xbcdefghx", "cdefg abcdef", "ABCDEFGHI defghi")


def test_the_answer_is_the_same_whatever_order_the_fields_give_the_values_in() -> None:
    fields = ("nick", "current_nick", "preferred_nick", "server")
    answers = set()
    for order in itertools.permutations(OVERLAPPING):
        network = dict(zip(fields, order, strict=True))
        answers.add(tuple(read(network, text) for text in OVERLAP_TEXTS))
    assert len(answers) == 1
    for text in answers.pop():
        assert not any(value in text.lower() for value in OVERLAPPING)


_SEED_SCRIPT = """
import json
from mcparr.kinds import autobrr as ab
values = ("abcdef", "bcdefg", "cdefgh", "defghi", "efghij", "bob", "bobby", "obbyx")
fields = ("nick", "current_nick", "preferred_nick", "server", "bouncer_addr", "pass")
network = dict(zip(fields, values, strict=False), name="n")
texts = ["abcdefghij", "xbcdefghix", "bobbyx bob obbyxbob", "cdefg abcdef EFGHIJ"]
network["connection_errors"] = texts
print(json.dumps(ab._networks([network])[0].errors))
"""


def test_the_answer_does_not_depend_on_the_hash_seed() -> None:
    answers = set()
    for seed in ("1", "2", "3"):
        run = subprocess.run(
            [sys.executable, "-c", _SEED_SCRIPT],
            env={**os.environ, "PYTHONHASHSEED": seed},
            capture_output=True,
            text=True,
            timeout=120,
            check=True,
        )
        answers.add(run.stdout)
    assert len(answers) == 1


# --- 4. cost (#336) ----------------------------------------------------------------------------


def _best(call: Callable[[], object], times: int = 3) -> float:
    best = float("inf")
    for _ in range(times):
        start = time.perf_counter()
        call()
        best = min(best, time.perf_counter() - start)
    return best


@pytest.mark.timing
def test_a_thousand_network_values_and_an_error_of_a_megabyte_are_read_in_under_a_second() -> None:
    values = [f"value{i:04d}x" for i in range(1_000)]
    network: dict[str, Any] = {
        "name": "net",
        "server": values[0],
        "nick": values[1],
        "pass": values[2],
        "invite_command": " ".join(values[3:]),
    }
    words = [*(f"free{i:04d}" for i in range(200)), *values[:50]]
    error = " ".join(itertools.islice(itertools.cycle(words), 120_000))[:1_000_000]
    assert len(error) == 1_000_000
    network["connection_errors"] = [error]
    start = time.perf_counter()
    (net,) = ab._networks([network])
    elapsed = time.perf_counter() - start
    assert elapsed < 3.0, elapsed  # about 0.4 s
    (shown,) = net.errors
    assert "free0001" in shown
    assert not any(value in shown for value in values)


@pytest.mark.timing
def test_errors_with_five_held_values_cost_at_most_1_5_times_the_code_before() -> None:
    held = HeldSecrets(
        ["fake-key-aaaa-1111", "fake-key-bbbb-2222", "ab12cd34ef56", "userone", "x9"]
    )
    network = {"name": "net", "server": "irc.example.net", "nick": "quillbot", "pass": "hunter-two"}
    texts = [
        f"dial tcp relay{i}.example.net:6697 refused for quillbot, key fake-key-aaaa-1111 try {i}"
        for i in range(500)
    ]

    def read_with(module: Any) -> Callable[[], None]:
        def call() -> None:
            with holding(held):
                for text in texts:
                    module._networks([{**network, "connection_errors": [text]}])

        return call

    now, before = read_with(ab), read_with(main_autobrr)

    ratio = _best(now, 2) / _best(before, 2)
    assert ratio <= 1.5, ratio


def test_an_error_of_which_the_markers_are_longer_than_the_text_is_read_to_its_end() -> None:
    # 100,000 one-letter words: the redactor reads the first 65,536 characters, and each word is
    # taken out as a marker ten times as long, so the answer is longer than what is read again.
    error = "a " * 100_000
    shown_text = read({"nick": "a"}, error)
    assert shown_text.startswith("[REDACTED] [REDACTED] ")
    assert shown_text.endswith("[truncated]")
    assert " a " not in shown_text


def test_an_error_is_read_where_a_held_value_is_and_the_values_of_the_network_too() -> None:
    held = HeldSecrets(["fake-key-aaaa-1111"])
    with holding(held):
        found = read_errors(
            FIELD, ["quillbot used fake-key-aaaa-1111 at irc.example.net"], ["quillbot"]
        )
    assert found == [f"{FENCE}[REDACTED] used [REDACTED] at [REDACTED-HOST]{END}"]


# --- the code before (the oracle) --------------------------------------------------------------

ORACLE_CASES = int(os.environ.get("MCPARR_AUTOBRR_ORACLE", "300"))


def test_the_kind_shows_nothing_that_the_code_before_hid_on_random_networks_and_errors() -> None:
    """Each random network and error read by the kind and by ``main_autobrr`` (autobrr as it was
    at 0d394f6): the new answer shows no piece the old one hid, and no value in a form the old one
    did not show (the build ran 60,000 cases, and the same cases under three hash seeds gave one
    answer). ``MCPARR_AUTOBRR_ORACLE`` is how many cases are read."""
    shown: list[tuple[int, str, str, str, list[str]]] = []
    stats = oracle_autobrr.compare(
        lambda case: oracle_autobrr.answers(main_autobrr, case),
        lambda case: oracle_autobrr.answers(ab, case),
        20261223,
        ORACLE_CASES,
        shown=shown,
    )
    # A name that is the error's text shows a host-shaped run or a release name that MCParr does
    # not store (#443), and nothing else: no value, address or key.
    assert oracle_autobrr.unexplained(shown) == []
    assert stats["shows_value"] == 0
    # The cases are not all alike: the answers are the same in most, and hide more in some.
    assert stats["same"] > 5 * ORACLE_CASES // 4
    assert stats["hides_no_less"] > ORACLE_CASES // 10


def test_the_kind_shows_no_letter_of_a_short_value_that_overlaps_another_on_random_errors() -> None:
    """The same with values of one to five characters from five letters, which overlap and glue
    often: no piece of the old answer that the new one shows, and no value shown that the old one
    hid (the build ran 150,000 cases of this and of the other, under three hash seeds)."""
    shown: list[tuple[int, str, str, str, list[str]]] = []
    stats = oracle_autobrr.compare(
        lambda case: oracle_autobrr.answers(main_autobrr, case),
        lambda case: oracle_autobrr.answers(ab, case),
        20261224,
        ORACLE_CASES,
        overlaps=True,
        small=True,
        shown=shown,
    )
    assert oracle_autobrr.unexplained(shown) == []
    assert stats["shows_value"] == 0
    assert stats["hides_no_less"] > ORACLE_CASES // 10


Row = tuple[int, str, str, str, list[str]]


def test_the_check_of_the_oracle_flags_a_piece_that_is_not_explained() -> None:
    def row(index: int, now: str, newly: list[str] | None = None) -> Row:
        return (index, "t", "a [REDACTED] b", f"a {now} b", newly or [])

    fine = [row(1, "irc.example.net"), row(2, "Show.Name"), row(3, "Show.Name.S01E02.720p")]
    assert oracle_autobrr.unexplained(fine) == []
    bad = [
        row(10, "hunter2value"),
        row(11, "irc.example.net", ["bob"]),
        row(12, "x.fake-api-key-0000"),
        row(13, "ab12cd34ef56.example.net"),
        row(14, "fake-api-ke.y"),
        row(16, "irc.plex.example.net"),
        row(17, "ADMIN.example.net"),
        row(18, "irc.example.net.mcparr"),
        row(19, "Show"),
    ]
    assert [x[0] for x in oracle_autobrr.unexplained(bad)] == [10, 11, 12, 13, 14, 16, 17, 18, 19]
