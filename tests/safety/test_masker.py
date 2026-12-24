"""The shared masker (#333), and Uptime Kuma's monitor names on it, against the migration bar.

1. Realistic text is unchanged: ``kuma_status`` returns each name of the corpus in
   ``masking_corpus.py`` as main (the snapshot's commit) returned it, under every hash seed, but
   for the differences in :data:`DIFFERENCES`, each of which masks more.
2. No credential leaks: each declared and held value, in each encoding the owner pinned on #333
   (made by encoders of the tests' own, not the masker's), at every offset across the cut, and
   overlapping another, leaves no fragment; a credential of 4 or more characters is masked inside
   a longer word too.
3. One pass: the output is the same in every order the values come in and under every hash seed,
   a value never matches inside a marker, and the cut never splits one.
4. Crafted differences inform: on the corpus and on crafted text, where the masker's output
   differs from main's ``text()`` (computed here, live), it shows no character or piece main's
   does not; :data:`SHOWS_OTHER` lists crafted text where it does, each with its reason.
"""

from __future__ import annotations

import html
import json
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from html.entities import codepoint2name
from pathlib import Path
from typing import Any
from urllib.parse import quote, quote_plus

import masking_corpus
import pytest
from time_limit import within

from mcparr.kinds.common import bounded_text, text, unfenced
from mcparr.safety.fence import TRUNCATION_MARKER, fence, one_line
from mcparr.safety.masker import (
    _JSON,
    _PERCENT,
    LOCKED,
    MARKERS,
    Category,
    Declared,
    Literal,
    Masker,
    Span,
    _alternatives,
    _json,
    _json_text,
    _latin_1,
    _latin_1_text,
    _search,
    _utf8,
    _utf8_text,
    mask,
    merged,
)
from mcparr.safety.redact import (
    HELD_MARK,
    REDACTED,
    TRUNCATED,
    HeldSecrets,
    holding,
    is_credential_name,
    redact,
    redact_strict,
    redact_within,
    shows_other,
    written_forms,
)
from mcparr.safety.urls import host_literals, url_literals

C, U = Category.CREDENTIAL, Category.USERINFO
LIMIT = 200
SNAPSHOT = json.loads(masking_corpus.SNAPSHOT.read_text(encoding="utf-8"))


def name(value: str, declared: Declared | None) -> str | None:
    return text("kuma", "monitor.name", value, max_length=LIMIT, declared=declared)


def main_name(value: str) -> str | None:
    """The text as main gave it: the redactor alone, as one line, cut to the limit, and fenced."""

    def make() -> str:
        shown, cut = redact_within(one_line(value), LIMIT)
        return fence("kuma", "monitor.name", shown, max_length=LIMIT, cut=cut)

    return bounded_text("kuma", "monitor.name", make, LIMIT)


def bare(fenced: str | None) -> str:
    """The text inside a fence, without the truncation notice and with each marker taken out."""
    shown = unfenced(fenced).removesuffix(TRUNCATION_MARKER)
    for marker in MARKERS:
        shown = shown.replace(marker, "")
    return shown


@pytest.fixture
def held() -> Iterator[HeldSecrets]:
    secrets = masking_corpus.held()
    with holding(secrets):
        yield secrets


# --- the masker ----------------------------------------------------------------------------------


def test_categories_run_from_the_most_restrictive_and_credentials_are_locked() -> None:
    assert next(iter(Category)) is C
    assert {C} == LOCKED
    with pytest.raises(ValueError, match="never shown"):
        Masker(Declared(), shown={C})


def test_a_shown_category_is_not_looked_for_but_the_same_value_as_a_credential_is() -> None:
    declared = Declared((Literal("fake-nick-0000", Category.IRC_NICK), Literal("other-0000", U)))
    shown = frozenset({Category.IRC_NICK})
    assert (
        mask("a fake-nick-0000 b other-0000", declared, shown=shown)
        == "a fake-nick-0000 b [REDACTED]"
    )
    both = Declared((*declared.literals, Literal("fake-nick-0000", C)))
    assert mask("a fake-nick-0000 b", both, shown=shown) == "a [REDACTED] b"


def test_overlapping_and_touching_spans_join_under_the_strictest_category() -> None:
    spans = [Span(4, 9, U), Span(0, 4, Category.IRC_NICK), Span(12, 14, C), Span(13, 20, U)]
    assert merged(spans) == [Span(0, 9, U), Span(12, 20, C)]
    masker = Masker(Declared((Literal("abcd1234", U), Literal("1234wxyz", C))))
    assert sorted(masker.spans("abcd1234wxyz")) == [Span(0, 8, U), Span(4, 12, C)]


def test_a_call_s_masker_is_kept_with_its_declared_values_only() -> None:
    # Made once for the texts of a call, and kept by the call's values alone: no masker outlives
    # them.
    declared = Declared((Literal("fake-pass-0000", C),))
    held = HeldSecrets(("fake-held-0000",))
    assert declared.masker(frozenset(), held) is declared.masker(frozenset(), held)
    assert declared.masker(frozenset(), held) is not declared.masker()
    same = Declared((Literal("fake-pass-0000", C),))
    assert same == declared
    assert same.masker() is not declared.masker()


def test_a_short_value_is_masked_only_as_a_whole_word() -> None:
    declared = Declared((Literal("ops", U),))
    assert (
        mask("ops tops ops_x ops1 (ops)", declared)
        == "[REDACTED] tops [REDACTED]_x ops1 ([REDACTED])"
    )


def test_a_value_split_by_a_character_a_fence_removes_is_found() -> None:
    declared = Declared((Literal("fake-pass-0000", C),))
    assert mask("x fake-\u200bpass-00\u00ad00 y", declared) == "x [REDACTED] y"


def test_a_value_is_found_in_each_form_an_app_writes_it_in() -> None:
    value = 'p@ss:w/rd&<0>"\u00e9%'
    declared = Declared((Literal(value, C),))
    for form in written_forms(value):
        assert mask(f"x {form} y", declared) == "x [REDACTED] y", form


def test_a_value_held_as_a_credential_too_is_masked_as_one() -> None:
    # A user name that is also a password (admin/admin), or held with no part known: a
    # credential, in any case and inside a longer word.
    with holding(HeldSecrets(("admin",), watch=("admin",))):
        assert mask("Router Admin page", Declared()) == "Router [REDACTED] page"
        assert mask("Router administration", Declared()) == "Router [REDACTED]istration"


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        ("Router Admin page", "Router Admin page"),
        ("Router admin page", "Router [REDACTED] page"),
        ("Router ADMIN page", "Router [REDACTED] page"),
        ("Router administration", "Router administration"),
        ("Router %61dmin page", "Router %61dmin page"),
        ("Router ad\u200bmin page", "Router [REDACTED] page"),
        ("Downloads Dashboard", "Downloads Dashboard"),
        ("old-dashboard_v2", "old-[REDACTED]_v2"),
    ],
)
def test_a_value_held_only_as_a_user_name_is_found_as_the_redactor_finds_it(
    value: str, shown: str
) -> None:
    # Until the user name toggle (#333): as written, all uppercase or all lowercase, as a whole
    # word if short, in the text and as a fence shows it, and noted when found.
    names = ("admin", "dashboard")
    held = HeldSecrets(names, watch=names, user_names=names)
    with holding(held):
        assert mask(value, Declared()) == shown
        assert redact(value) == shown
    assert bool(held.seen) == (shown != value)
    # Watched or not.
    with holding(HeldSecrets(names, user_names=names)):
        assert mask(value, Declared()) == shown


@pytest.mark.parametrize(
    "written",
    [
        # A form: "+" for a space, read before the escapes, so "%2B" stays a "+".
        "fake+pass%2B0000+x",
        "fake+pass%2b0000%20x",
        # Split by an ignorable character that is itself encoded, or inside an encoded value.
        "fake%20pass%E2%80%8B%2B0000%20x",
        "fake&#32;pass&#x200b;+0000&#32;x",
        "fake\\u0020pass\\u2060+0000\\u0020x",
        "fake%20pass\u200b%2B0000%20x",
    ],
)
def test_a_value_is_found_in_a_form_and_when_split_inside_an_encoding(written: str) -> None:
    declared = Declared((Literal("fake pass+0000 x", C),))
    assert mask(f"a {written} b", declared) == "a [REDACTED] b"


def test_a_value_after_an_escape_left_as_written_is_mapped_back_to_its_place() -> None:
    declared = Declared((Literal("fake-pass-0000", C),))
    assert mask("&nosuch; x&amp;y fake&#45;pass-0000!", declared) == "&nosuch; x&amp;y [REDACTED]!"


def _cases(value: str) -> list[str]:
    """``value`` in title case, upper and lower case, case-folded, swapped, and in two mixed full
    cases (each character upper or lower case in turn), each as Python changes it."""
    mixed = "".join(c.upper() if i % 2 else c.lower() for i, c in enumerate(value))
    other = "".join(c.lower() if i % 2 else c.upper() for i, c in enumerate(value))
    changes = (str.title, str.upper, str.lower, str.casefold, str.swapcase, str.capitalize)
    return [*(change(value) for change in changes), value.casefold().upper(), mixed, other]


@pytest.mark.parametrize(
    "value",
    [
        "\u00dftra\u00dfe99",
        "\ufb01nal-\ufb02ag-7",
        "\u0130stanbul-77",
        "\u0149apple-4\u01f0",
        # "ẞ", whose upper case is itself and whose folded case is "ss": "KQSSWZ9".
        "Kq\u1e9ewz9",
    ],
)
def test_a_credential_is_found_in_a_case_that_changes_a_character_s_length(value: str) -> None:
    # Upper case writes "ß" as "SS" and "ﬁ" as "FI": declared or held, the value is found in
    # every such case, mixed ones too.
    declared = Declared((Literal(value, C),))
    for written in _cases(value):
        assert mask(f"x {written} y", declared) == "x [REDACTED] y", written
        with holding(HeldSecrets((value,))):
            assert mask(f"x {written} y", Declared()) == "x [REDACTED] y", written


@pytest.mark.parametrize(
    "written",
    [
        "Stra%C3%9Fe99",
        "Stra%DFe99",
        "Stra&szlig;e99",
        "Stra\\u00dfe99",
        "Stra&#223;e99",
        "Stra%C3%9F\u200be99",
    ],
)
def test_a_credential_is_found_where_an_escape_changes_its_case_s_length(written: str) -> None:
    # "ß" folds to "ss": written so inside an escape, the value is still found.
    declared = Declared((Literal("STRASSE99", C),))
    assert mask(f"x {written} y", declared) == "x [REDACTED] y"
    with holding(HeldSecrets(("STRASSE99",))):
        assert mask(f"x {written} y", Declared()) == "x [REDACTED] y"


def test_held_values_and_declared_ones_are_masked_in_one_pass() -> None:
    declared = Declared((Literal("1234wxyzQRST", C),))
    # A held value and a declared one that overlap, as long as each other: hidden together.
    with holding(HeldSecrets(("abcd1234wxyz",))):
        assert mask("x abcd1234wxyzQRST y", declared) == "x [REDACTED] y"


def test_a_watched_held_value_is_noted_unless_the_whole_text_is_masked(held: HeldSecrets) -> None:
    assert mask("dashboard's NAS", Declared()) == "[REDACTED]'s NAS"
    assert held.seen == {"dashboard"}
    held.seen.clear()
    # A text with a marker of its own, where the shape passes fall back, is masked whole, so the
    # name is not shown and not noted.
    assert mask("dashboard [REDACTED] sid_1=abc123", Declared()) is None
    assert held.seen == set()
    # Where the text is masked by words, the name is hidden, and noted.
    assert mask("dashboard x Bearer abcdef123!2001:db8::1 y", Declared()) == (
        "[REDACTED] x Bearer [REDACTED] y"
    )
    assert held.seen == {"dashboard"}


@pytest.mark.parametrize(
    ("value", "older", "masked"),
    [
        # The fixed passes show more here than f2c9936's, so redact() gives f2c9936's output.
        (
            "x Bearer abcdef123!2001:db8::1 y",
            "x Bearer [REDACTED]![REDACTED-IP] y",
            "x Bearer [REDACTED] y",
        ),
        # The passes for a mark show more than those without one, whose output redact() gives.
        (f"Bearer {HELD_MARK}Bearer abc", "Bearer [REDACTED] abc", "Bearer [REDACTED] abc"),
    ],
)
def test_strict_mode_masks_the_words_where_redact_gives_older_output(
    value: str, older: str, masked: str
) -> None:
    assert main_name(value) == fence("kuma", "monitor.name", older)
    assert redact_strict(value) is None
    assert name(value, Declared()) == fence("kuma", "monitor.name", masked)


_RUNS = [
    "%41%42",
    "%c3%a9",
    "%C3%A9",
    "%C3",
    "%C3%",
    "%E2%82",
    "%E2%82%AC",
    "%E2%82%ac%E2%82",
    "%FF",
    "%ff%41",
    "%80",
    "%C3%28",
    "%F0%9F%98%80",
    "%F0%9F%98",
    "%ED%A0%80",
    "%C0%80",
    "%EF%BF%BD",
    "%E9%85",
    "%C3%A9%FF%C3%A9",
    "%41%C3%B1%E9",
    "%e2%82%AC%C3",
]


def _kept(text: str) -> str:
    """``text`` with the digits of each escape in it in capitals: the one way the text the masker
    searches (:func:`_utf8_text`) differs from the pieces joined, in an escape left as written."""
    return re.sub(r"%[0-9a-fA-F]{2}", lambda m: m.group(0).upper(), text)


@pytest.mark.parametrize("run", _RUNS)
def test_a_decoded_view_reads_as_the_pieces_its_edits_map_back(run: str) -> None:
    (match,) = _PERCENT.finditer(run)
    assert _kept(_utf8_text(match)) == _kept("".join(c for c, _, _ in _utf8(match)))
    assert _latin_1_text(match) == "".join(c for c, _, _ in _latin_1(match))


@pytest.mark.parametrize(
    "escape",
    [
        "\\u0041",
        "\\u00E9",
        "\\u20ac",
        "\\ud83d\\ude00",
        "\\uD83D\\uDE00",
        "\\ud800",
        "\\udc00",
        "\\n",
        '\\"',
        "\\\\",
        "\\/",
        "\\t",
        "\\u0000",
    ],
)
def test_a_json_escape_reads_as_the_piece_its_edit_maps_back(escape: str) -> None:
    (match,) = _JSON.finditer(escape)
    assert _json_text(match) == "".join(c for c, _, _ in _json(match))


@pytest.mark.parametrize(
    ("value", "text", "masked"),
    [
        # An escape that starts no character, left as written, is not read as one.
        ("abcd1234", "x%C3abcd1234 y", "x%C3[REDACTED] y"),
        ("abcd1234", "x%C3%41bcd1234 y", "x%C3[REDACTED] y"),
        ("abcd1234", "x%FFabcd1234 y", "x%FF[REDACTED] y"),
        ("abcd1234", "x%E2%82abcd1234 y", "x%E2%82[REDACTED] y"),
        ("abcd1234", "abcd1234%C3 y", "[REDACTED]%C3 y"),
        ("abcd1234", "abcd1234%FF y", "[REDACTED]%FF y"),
        ("abcd1234", "abcd1234%E2%82 y", "[REDACTED]%E2%82 y"),
        # In Latin-1 "%E9%85" is two characters, and a secret may hold both.
        ("\u00e9\u0085yz9", "x%E9%85yz9 y", "x[REDACTED] y"),
        ("yz99\u00e9", "x%79%7a99%E9 y", "x[REDACTED] y"),
    ],
)
def test_a_value_beside_an_escape_that_starts_no_character_is_masked_exactly(
    value: str, text: str, masked: str
) -> None:
    assert mask(text, Declared((Literal(value, C),))) == masked


@pytest.mark.parametrize(
    ("value", "text", "masked"),
    [
        # A match inside a run of characters that fold to two, at its start, its end, and both.
        ("ssss", "a\u00df\u00dfb", "a[REDACTED]b"),
        ("ssab", "x\u00df\u00dfab", "x\u00df[REDACTED]"),
        ("abss", "ab\u00df\u00dfx", "[REDACTED]\u00dfx"),
        ("abssss", "ab\u00df\u00dfx", "[REDACTED]x"),
        ("sssab", "\u00df\u00dfab", "[REDACTED]"),
        ("ssss", "a\u00df\u00df\u00dfb", "a[REDACTED]b"),
        ("abcd\u00df\u00df", "xabcd\u00df\u00dfy", "x[REDACTED]y"),
        ("abcd\ufb01\ufb01", "xabcd\ufb01\ufb01y", "x[REDACTED]y"),
        ("abcdfifi", "xabcd\ufb01\ufb01y", "x[REDACTED]y"),
        ("abcdfif", "xabcd\ufb01\ufb01y", "x[REDACTED]y"),
        ("fifi", "a\ufb01\ufb01b", "a[REDACTED]b"),
        ("ifib", "a\ufb01\ufb01b", "a[REDACTED]"),
        ("ABCDSS", "xabcd\u00df\u00dfy", "x[REDACTED]\u00dfy"),
    ],
)
def test_a_match_inside_a_run_of_folded_characters_is_masked_exactly(
    value: str, text: str, masked: str
) -> None:
    assert mask(text, Declared((Literal(value, C),))) == masked


def test_invisible_characters_count_for_no_length() -> None:
    # Three zero-width spaces and "ab" are two characters long, so "ab" is a short value: masked
    # as a whole word, never inside one.
    value = "\u200b\u200b\u200bab"
    declared = Declared((Literal(value, C),))
    assert mask("cabal ab abc", declared) == f"cabal {REDACTED} abc"
    assert mask(f"cabal {value} abc", declared) == f"cabal {REDACTED} abc"
    # With four characters it is a long credential: masked inside a word.
    long = Declared((Literal("\u200b\u200b\u200babcd", C),))
    assert mask("xabcdx", long) == f"x{REDACTED}x"


@pytest.mark.timing
def test_a_long_text_with_many_declared_values_is_masked_in_linear_time() -> None:
    # A megabyte of text that starts each value without ending it, a thousand declared values
    # and a held one: about 0.1 s, and 0.3 s measured for coverage, with room for a slow run.
    declared = Declared(tuple(Literal(f"fake-value-{i:04d}", C) for i in range(1000)))
    value = "fake-held-0000 fake-value-0999 " + "fake-value-000 " * 70_000
    with holding(HeldSecrets(["fake-held-0000"])):
        masked = within(3, lambda: mask(value, declared))
    assert masked is not None
    assert masked.startswith(f"{REDACTED} {REDACTED} fake-value-000 ")
    assert masked.endswith(TRUNCATED)


@pytest.mark.timing
def test_a_long_encoded_text_is_masked_in_linear_time() -> None:
    # 125 KB with a percent escape (UTF-8 and Latin-1), an HTML or JSON one, a "+", a
    # default-ignorable character, and a character that case-folds to more than one ("ß", "ﬁ"),
    # so every view of the text is built, and a thousand declared values and a held one, written
    # so at its start. It takes about 0.35 s measured for coverage, with branches; 250 KB took
    # 0.47 s, too near the limit for a slow run. A search that is not linear takes over 10 s.
    declared = Declared(tuple(Literal(f"fake-value-{i:04d}", C) for i in range(1000)))
    start = (
        "fake%2Dheld%2D0000 fake&#45;value&#x2d;0999 fake\\u002dvalue-0998 fake-\u200bvalue-0997 "
    )
    words = "word%2D0 word&#45;1 word\\u002d2 word-\u200b3 stra\u00dfe%E9 \ufb01ne+x "
    value = start + words * (125_000 // len(words))
    with holding(HeldSecrets(["fake-held-0000"])):
        masked = within(3, lambda: mask(value, declared))
    assert masked is not None
    assert masked.startswith(f"{REDACTED} {REDACTED} {REDACTED} {REDACTED} word%2D0 ")
    assert masked.endswith(TRUNCATED)


@pytest.mark.timing
def test_a_long_text_with_split_escapes_and_selectors_is_masked_in_linear_time() -> None:
    # 60 KB where each word has an escape split by an invisible character (so the text is read
    # with those taken out too), and a short credential beside a selector (U+FE0F), whose word
    # boundary is judged in the text as it is shown (#350). About 0.25 s measured for coverage,
    # with branches. A search that is not linear takes over 10 s.
    declared = Declared(
        (*(Literal(f"fake-value-{i:04d}", C) for i in range(100)), Literal("ab1", C))
    )
    words = "ab\u200b1\ufe0fa fake%2\u200bDvalue%2D0001 x\u200b%4\ufe0f1 "
    value = words * (60_000 // len(words))
    with holding(HeldSecrets(["fake-held-0000"])):
        masked = within(3, lambda: mask(value, declared))
    assert masked is not None
    assert masked.startswith(f"{REDACTED}\ufe0fa {REDACTED} x%4\ufe0f1 {REDACTED}\ufe0fa ")


@pytest.mark.timing
def test_many_repeated_matches_in_an_encoded_text_are_mapped_back_in_linear_time() -> None:
    # 250 KB with a value written with an escape in every word: each match is mapped back to its
    # place through the view's edits, which a scan from the start would make quadratic.
    declared = Declared((Literal("fake-value-0001", C),))
    word = "fake%2Dvalue-0001 "
    value = word * (250_000 // len(word))
    masked = within(3, lambda: mask(value, declared))
    assert masked is not None
    assert masked.startswith(f"{REDACTED} {REDACTED} ")
    assert masked.endswith(TRUNCATED)


def test_forms_that_branch_deeper_than_a_pattern_nests_are_searched_one_by_one() -> None:
    # Each form one character longer than the one before: a trie of them nests a group for each,
    # deeper than the re module compiles. Each form is then an alternative of its own, longest
    # first, as a search found them before the trie.
    forms = ["9" * n for n in range(4, 600)]
    assert _search(forms, lambda char: char, "", re.NOFLAG) == "|".join(reversed(forms))
    trie = _search(forms[:20], lambda char: char, "", re.NOFLAG)
    assert trie != "|".join(reversed(forms[:20]))
    assert [m.group(1) for m in re.finditer(f"(?=({trie}))", "9" * 10)] == [
        "9" * n for n in range(10, 3, -1)
    ]


def test_redact_strict_gives_redact_s_output_elsewhere() -> None:
    assert redact_strict(f"token=abc {HELD_MARK} at 192.0.2.1") == (
        "token=[REDACTED] [REDACTED] at [REDACTED-IP]"
    )


@pytest.mark.parametrize(
    ("parameter", "credential"),
    [
        ("apikey", True),
        ("MY_TOKEN", True),
        ("passkey", True),
        ("QBT_SID_8080", True),
        ("ratingKey", False),
        ("session_key", False),
        ("q", False),
        ("tokens", False),
        ("", False),
    ],
)
def test_a_credential_parameter_name(parameter: str, credential: bool) -> None:
    assert is_credential_name(parameter) is credential


def test_a_value_with_a_lone_surrogate_has_forms() -> None:
    assert {"ab\ud800cd", "abcd"} <= written_forms("ab\ud800cd")


def test_the_fence_cut_moves_back_only_from_a_marker_it_would_split() -> None:
    value = "x" * 195 + REDACTED + "tail"
    assert (
        unfenced(fence("s", "f", value, max_length=200)) == "x" * 195 + "[REDA" + TRUNCATION_MARKER
    )
    kept = unfenced(fence("s", "f", value, max_length=200, whole=MARKERS))
    assert kept == "x" * 195 + TRUNCATION_MARKER
    ends = unfenced(fence("s", "f", "x" * 190 + REDACTED + "tail", max_length=200, whole=MARKERS))
    assert ends == "x" * 190 + REDACTED + TRUNCATION_MARKER


# --- bar 1: realistic text is unchanged ---------------------------------------------------------

_IP_AND_JWT = (
    "=[REDACTED-IP]eyJdpfWkgMKn0Je.hLhb4aSmUk63.Pu6Mgqa.b@mail.example.org"
    "920e23fc3103aadcca5da9e661c3a0f43c2x3u@example.com"
    "acBP0Eg4Mi8a2zz2aax2cb7ca775077f411f2001a95a31725e1b57"
)
_W = "<<untrusted:kuma.monitor.name>>"
_REASON_DECLARED = "a declared value of a monitor's URL, masked wherever it stands (bar 3)"
_REASON_USER = (
    "the user name of a monitor's URL, declared as a user_name and masked as a whole word in "
    "any case (step 4g)"
)
_REASON_HOST = (
    "the host of a monitor's URL or its hostname label, declared as an address and masked in "
    "any case (step 4g)"
)
_REASON_CUT = "the cut no longer splits a marker: main showed its start (#333)"
_REASON_PASSWORD = "a password with punctuation before an @ and a host, masked whole (#357)"
_FUZZED = "%%a.bx@3-1.com_.@db4.example.org:F2TUmv!byazcyy@4xe1y2b.y5d1xyc.example.org"
# Each corpus name kuma_status now returns otherwise than main: what it returns, and why.
DIFFERENCES: dict[str, tuple[str, str]] = {
    _IP_AND_JWT: (
        f"{_W}=[REDACTED-IP][REDACTED-EMAIL]@example.[REDACTED]<</>>",
        _REASON_PASSWORD,
    ),
    "Backups fake-password-0000": (f"{_W}Backups [REDACTED]<</>>", _REASON_DECLARED),
    "Push fake-token-0000": (f"{_W}Push [REDACTED]<</>>", _REASON_DECLARED),
    "Edge fake%40pass-0002 and fake@pass-0002": (
        f"{_W}Edge [REDACTED] and [REDACTED]<</>>",
        _REASON_DECLARED,
    ),
    "Status fake-apikey-0003": (f"{_W}Status [REDACTED]<</>>", _REASON_DECLARED),
    "Sonarr " * 27 + "at 192.0.2.10 is down": (
        f"{_W}{'Sonarr ' * 27}at {TRUNCATION_MARKER}<</>>",
        _REASON_CUT,
    ),
    # Main showed "a9d" after the colons, which the pass for a password masks with the marker.
    'apikey=Y1Z":65:62::9143a1:b:b9:a9d[REDACTED-EMAIL] =Pa55word': (
        f'{_W}apikey=[REDACTED]":65:62::9143a1:b:b9:[REDACTED-EMAIL] =Pa55word<</>>',
        _REASON_PASSWORD,
    ),
    # Main showed the password up to its "!".
    _FUZZED: (f"{_W}[REDACTED-EMAIL]_.@db4.example.org:[REDACTED-EMAIL]<</>>", _REASON_PASSWORD),
    # Main cut the password, which it did not hold, and showed its first five characters.
    "Long " * 39 + "fake-password-0000 end": (
        f"{_W}{'Long ' * 39}{TRUNCATION_MARKER}<</>>",
        f"{_REASON_DECLARED}; {_REASON_CUT}",
    ),
    "Router Admin page": (f"{_W}Router [REDACTED] page<</>>", _REASON_USER),
    "Admin": (f"{_W}[REDACTED]<</>>", _REASON_USER),
    "NAS nas.example.com": (f"{_W}NAS [REDACTED]<</>>", _REASON_HOST),
    "Nas.Example.Com:443 ping": (f"{_W}[REDACTED]:443 ping<</>>", _REASON_HOST),
    "media-01.example.net up": (f"{_W}[REDACTED] up<</>>", _REASON_HOST),
    "pve01 down": (f"{_W}[REDACTED] down<</>>", _REASON_HOST),
    "PVE01": (f"{_W}[REDACTED]<</>>", _REASON_HOST),
    "Registry registry.example.com:5000": (f"{_W}Registry [REDACTED]:5000<</>>", _REASON_HOST),
    "status.example.net": (f"{_W}[REDACTED]<</>>", _REASON_HOST),
    "Web status.example.net": (f"{_W}Web [REDACTED]<</>>", _REASON_HOST),
    "Watcher heartbeat": (f"{_W}[REDACTED] heartbeat<</>>", _REASON_USER),
    "WATCHER": (f"{_W}[REDACTED]<</>>", _REASON_USER),
    "probe7 and Probe7": (f"{_W}[REDACTED] and [REDACTED]<</>>", _REASON_USER),
    "watcher heartbeat": (f"{_W}[REDACTED] heartbeat<</>>", _REASON_USER),
    "probe7 edge": (f"{_W}[REDACTED] edge<</>>", _REASON_USER),
}
SEEDS = ("0", "1", "2", "7", "42", "1234", "4294967295", "random")


@pytest.fixture(scope="module")
def seeded() -> dict[tuple[str, str], Any]:
    """What a process gives under each hash seed: for the corpus (``"corpus"``), and for every
    order of the permuted values (``"permutations"``), all run at once."""
    script = str(Path(masking_corpus.__file__))
    modes = {"corpus": (), "permutations": ("--permutations",)}
    runs = {
        (seed, mode): subprocess.Popen(
            [sys.executable, script, *flags],
            env={**os.environ, "PYTHONHASHSEED": seed},
            stdout=subprocess.PIPE,
            text=True,
        )
        for seed in SEEDS
        for mode, flags in modes.items()
    }
    out: dict[tuple[str, str], Any] = {}
    for key, run in runs.items():
        stdout, _ = run.communicate(timeout=600)
        assert run.returncode == 0, key
        out[key] = json.loads(stdout)
    return out


def test_the_snapshot_is_main_s() -> None:
    assert SNAPSHOT["commit"] == masking_corpus.COMMIT
    assert SNAPSHOT["held"] == list(masking_corpus.HELD)
    assert SNAPSHOT["urls"] == list(masking_corpus.URLS)
    assert len(SNAPSHOT["rows"]) > 200


@pytest.mark.parametrize("seed", SEEDS)
def test_the_corpus_is_returned_as_main_returned_it(
    seed: str, seeded: dict[tuple[str, str], Any]
) -> None:
    returned = seeded[seed, "corpus"]
    expected = [DIFFERENCES.get(n, (main, ""))[0] for n, main in SNAPSHOT["rows"]]
    assert returned == expected


@pytest.mark.parametrize(("corpus_name", "now"), [(n, d[0]) for n, d in DIFFERENCES.items()])
def test_each_difference_is_in_the_corpus_and_masks_more(corpus_name: str, now: str) -> None:
    [main] = [out for n, out in SNAPSHOT["rows"] if n == corpus_name]
    assert now != main
    assert not shows_other(unfenced(now), unfenced(main))


# --- bar 2: no credential leaks -----------------------------------------------------------------

DECLARED = Declared(
    (
        Literal("fake-password-0000", C),
        Literal("fake-token-0000", C),
        Literal('p@ss:w/rd&<0>"\u00e9%', C),
        Literal("s3cr3t!", C),
        # Characters whose change of case changes their length: "SS" for "ß", "FI" for "ﬁ".
        Literal("Stra\u00dfe-\ufb01x9", C),
        Literal("\u0130\u0149\u01f0\u0390\u1f80\u1e9e-77", C),
        # Ending in a run of such characters, a match that ends inside the run.
        Literal("abcd\u00df\u00df", C),
        Literal("abcd\ufb01\ufb01", C),
    )
)
# Text around a value, which no encoding of a value here holds.
FILLER = " "
# Default-ignorable characters a value is split by: soft hyphen, combining grapheme joiner,
# Hangul filler, Mongolian vowel separator, zero-width space and joiner, word joiner, byte order
# mark, both emoji variation selectors, a musical format character and a tag.
IGNORABLE = "\u00ad\u034f\u115f\u180e\u200b\u200d\u2060\ufeff\ufe0e\ufe0f\U0001d173\U000e0001"


def _percent(value: str, encoding: str, *, every: bool = False) -> list[str]:
    """``value`` percent-encoded in ``encoding`` by urllib, and with every byte encoded."""
    try:
        data = value.encode(encoding)
    except UnicodeEncodeError:
        return []
    all_bytes = "".join(f"%{byte:02X}" for byte in data)
    return [
        quote(value, safe="", encoding=encoding),
        quote(value, encoding=encoding),
        quote_plus(value, safe="", encoding=encoding),
        *([all_bytes, all_bytes.lower()] if every else []),
    ]


def encoded(value: str) -> list[str]:
    """``value`` in each encoding bar 2 names (#333), each made by an encoder of its own, not by
    the masker's: case changes; percent-encoding in UTF-8 and in Latin-1; JSON string escapes;
    HTML character references, decimal, hex, zero-padded and named; and the value split by
    default-ignorable characters."""
    named = "".join(f"&{codepoint2name[ord(c)]};" if ord(c) in codepoint2name else c for c in value)
    forms = [
        value,
        value.upper(),
        value.lower(),
        value.swapcase(),
        value.title(),
        *_percent(value, "utf-8", every=True),
        *_percent(value, "latin-1", every=True),
        quote(value, safe="").lower(),
        json.dumps(value)[1:-1],
        json.dumps(value, ensure_ascii=False)[1:-1],
        "".join(f"\\u{ord(c):04x}" for c in value),
        value.encode("ascii", "xmlcharrefreplace").decode("ascii"),
        "".join(f"&#{ord(c)};" for c in value),
        "".join(f"&#x{ord(c):x};" for c in value),
        "".join(f"&#X{ord(c):X};" for c in value),
        "".join(f"&#{ord(c):07d};" for c in value),
        "".join(f"&#x{ord(c):06x};" for c in value),
        named,
        html.escape(value),
        *(char.join(value) for char in IGNORABLE),
    ]
    # Each change of case, encoded; and split by a zero-width space, as written and
    # percent-encoded (the longer forms would pass the cut).
    for cased in _changes_of_case(value):
        split = "\u200b".join(cased)
        forms += [
            quote(cased, safe=""),
            *_percent(cased, "latin-1")[:1],
            json.dumps(cased)[1:-1],
            "".join(f"&#{ord(c)};" for c in cased),
            "".join(f"&#x{ord(c):x};" for c in cased),
            "".join(
                f"&{codepoint2name[ord(c)]};" if ord(c) in codepoint2name else c for c in cased
            ),
            split,
            quote(split, safe=""),
        ]
    return list(dict.fromkeys(forms))


def _changes_of_case(value: str) -> list[str]:
    """``value`` in upper case, title case, case-folded, and in two mixed full cases (each
    character upper or lower case in turn), each as Python changes it."""
    mixed = "".join(c.upper() if i % 2 else c.lower() for i, c in enumerate(value))
    other = "".join(c.lower() if i % 2 else c.upper() for i, c in enumerate(value))
    return [value.upper(), value.title(), value.casefold(), mixed, other]


def _values() -> list[str]:
    """The credentials: a value held only as a user name keeps the redactor's matching until its
    toggle, outside bar 2 (#333)."""
    held = [v for v in masking_corpus.HELD if v not in masking_corpus.USER_NAMES]
    return [lit.value for lit in DECLARED.literals] + held


def _across_the_cut(form: str) -> Iterator[str]:
    """``form`` at every offset from just before the cut to just after it."""
    for start in range(LIMIT - len(form) - 1, LIMIT + 2):
        yield FILLER * start + form + FILLER * 30


def _left(fenced: str | None) -> str:
    """What is left of a value in ``fenced``, a value among filler: all but the filler."""
    return bare(fenced).replace(FILLER, "")


def test_the_filler_is_in_no_encoding() -> None:
    assert all(FILLER not in form for v in _values() for form in encoded(v))


def test_the_encoders_write_each_value_otherwise() -> None:
    # Each value is written in many ways, so the sweep below checks more than one form.
    assert all(len(encoded(v)) > 20 for v in _values())


@pytest.mark.parametrize("value", _values())
def test_no_encoding_leaves_a_fragment_at_any_offset_across_the_cut(
    held: HeldSecrets, value: str
) -> None:
    for form in encoded(value):
        for written in _across_the_cut(form):
            assert _left(name(written, DECLARED)) == "", (form, written.index(form[0]))


@pytest.mark.parametrize(
    ("literal", "value", "masked"),
    [
        # A credential of 4 or more characters, inside a longer word too.
        (Literal("s3cr3t!", C), "boxs3cr3t!y and S3CR3T!", "box[REDACTED]y and [REDACTED]"),
        (Literal("ab12", C), "xab12y", "x[REDACTED]y"),
        # A shorter credential, and any other value under 8, only as a whole word.
        (Literal("ab1", C), "xab1y ab1", "xab1y [REDACTED]"),
        (Literal("opsuser", U), "xopsusery opsuser", "xopsusery [REDACTED]"),
        (Literal("opsuser1", U), "xopsuser1y", "x[REDACTED]y"),
    ],
)
def test_where_a_value_is_masked_by_its_category_and_length(
    literal: Literal, value: str, masked: str
) -> None:
    assert mask(value, Declared((literal,))) == masked


def test_a_held_credential_and_a_held_user_name_follow_the_same_rules() -> None:
    with holding(HeldSecrets(("pw12", "bob"), watch=("bob",))):
        assert mask("xpw12y bobby bob", Declared()) == "x[REDACTED]y bobby [REDACTED]"


@pytest.mark.parametrize(
    ("first", "second", "declared_both"),
    [
        # As in #311: as long as each other, and overlapping, one held and one declared.
        ("abcd1234wxyz", "1234wxyzQRST", False),
        ("fake-nick-0001", "nick-0001-tail", True),
        # One inside the other.
        ("pass-0000", "fake-pass-0000-x", True),
    ],
)
def test_overlapping_values_leave_no_fragment_at_any_offset(
    first: str, second: str, declared_both: bool
) -> None:
    if first in second:
        joined = second
    else:
        overlap = max(n for n in range(len(first)) if second.startswith(first[len(first) - n :]))
        joined = first + second[overlap:]
    literals = [Literal(second, C)] + ([Literal(first, U)] if declared_both else [])
    with holding(HeldSecrets(() if declared_both else (first,))):
        for form in (joined, "\u200b".join(joined), quote(joined, safe="").upper()):
            for written in _across_the_cut(form):
                assert _left(name(written, Declared(tuple(literals)))) == "", written


# --- bar 3: one pass ------------------------------------------------------------------------------


def test_every_order_of_the_values_gives_one_output() -> None:
    outputs = masking_corpus.permutation_outputs()
    assert all(len(found) == 1 for found in outputs.values())


@pytest.mark.parametrize("seed", SEEDS)
def test_every_hash_seed_gives_the_same_output_in_every_order(
    seed: str, seeded: dict[tuple[str, str], Any]
) -> None:
    assert seeded[seed, "permutations"] == masking_corpus.permutation_outputs()


def test_a_value_that_is_part_of_a_marker_never_matches_inside_one() -> None:
    plain = "at 192.0.2.1 and ops@example.org, token=fake-SECRETtok0123, https://t.example/announce"
    parts = ("REDACTED", "EDACTED-I", "ACTED-EMAIL", "REDACTED-URL", "mcparrheld", HELD_MARK)
    declared = Declared(tuple(Literal(p, C) for p in parts))
    assert (
        name(plain, declared)
        == main_name(plain)
        == fence(
            "kuma",
            "monitor.name",
            "at [REDACTED-IP] and [REDACTED-EMAIL], token=[REDACTED], [REDACTED-URL]",
        )
    )


def test_a_value_that_is_part_of_a_marker_masks_its_own_occurrences() -> None:
    declared = Declared((Literal("REDACTED", C), Literal("mcparrheld", C)))
    shown = name(f"REDACTED x {HELD_MARK} y mcparrheld at 192.0.2.1", declared)
    assert shown == fence(
        "kuma", "monitor.name", "[REDACTED] x [REDACTED] y [REDACTED] at [REDACTED-IP]"
    )


@pytest.mark.parametrize(
    ("value", "marker"),
    [
        ("192.0.2.10", "[REDACTED-IP]"),
        ("ops@example.org", "[REDACTED-EMAIL]"),
        ("https://t.example/announce?passkey=fakepk", "[REDACTED-URL]"),
        ("fake-password-0000", REDACTED),
        ("[REDACTED-HOST]", "[REDACTED-HOST]"),
    ],
)
def test_the_cut_never_splits_a_marker(value: str, marker: str) -> None:
    for start in range(LIMIT - len(marker) - 2, LIMIT + 2):
        shown = unfenced(name(" " * start + value + " " * 40, DECLARED))
        body = shown.removesuffix(TRUNCATION_MARKER)
        assert not any(body.endswith(m[:k]) for m in MARKERS for k in range(1, len(m))), start
        assert body.rstrip(" ") in (" " * start + marker, ""), start


# --- bar 4: differences from main, computed live ----------------------------------------------

# Crafted text on which the masker's output may differ from main's: held and declared values in
# encoded forms, around shapes, at the cut, and text the strict mode masks whole.
CRAFTED = (
    "https://watcher:fake-password-0000@203.0.113.5/?token=fake-token-0000",
    "fake%2Dpassword%2D0000 and FAKE-TOKEN-0000",
    "fake-password-0000@example.org and token=fake-token-0000&x=1",
    "Bearer fake-password-0000 and Bearer uk1_fakeKumaKey0000",
    "fake-api-key-0000Bearer abc",
    "Bearer fake-api-key-0000Bearer abc",
    "x Bearer abcdef123!2001:db8::1 y",
    "uk1_fakeKumaKey0000\u200b and fake-\u200bapi-key-0000",
    "uk1%5FfakeKumaKey0000 and fake\\u002dapi-key-0000",
    "p%40ss%3Aw%2Frd%26%3C0%3E%22%C3%A9%25 at 198.51.100.1",
    "watcher@example.org watcher.example.com",
    "Ab1" * 7 + "fake-password-0000" + "Ab1" * 7,
    " " * 190 + "192.0.2.10 down",
    " " * 195 + "fake-token-0000 x",
    "token=" + "x" * 190 + "fake-api-key-0000",
)
# The crafted cases on which the masker shows a character or a piece main does not: the values
# held, and why. None breaks bar 1, 2 or 3.
SHOWS_OTHER: dict[str, tuple[tuple[str, ...], str]] = {
    # From test_held_forms: a held value in a form 0.4.1 did not hold (.NET's decimal entity).
    # Main's 0.4.1 bound masked the whole text, since the marker is shorter than that form and the
    # cut so shows more of the words after it than 0.4.1's text did. The value is masked, and the
    # bound is replaced by this test (#333, Decisions).
    "note caf&#233;-pass " + "word " * 80: (
        ("caf\u00e9-pass",),
        "main's 0.4.1 bound masked the whole text; the masker masks the held value and shows "
        "the words after it, up to the cut",
    ),
}


def _bar_4_texts() -> list[str]:
    forms = [f"x {form} y" for value in _values() for form in encoded(value)]
    return [*(n for n, _ in SNAPSHOT["rows"]), *CRAFTED, *forms]


def _declared_for_the_corpus() -> Declared:
    """What Kuma declares for the corpus's call, with the values of bar 2."""
    found = {
        lit for url in masking_corpus.URLS for lit in url_literals(url, users=True, hosts=True)
    }
    found |= {lit for host in masking_corpus.HOSTS for lit in host_literals(host)}
    ordered = sorted(found, key=lambda lit: (lit.value, lit.category))
    return Declared((*ordered, *DECLARED.literals))


def test_differences_from_main_show_nothing_main_hid(held: HeldSecrets) -> None:
    declared = _declared_for_the_corpus()
    shown_other: dict[str, tuple[str | None, str | None]] = {}
    for value in _bar_4_texts():
        main, now = main_name(value), name(value, declared)
        if now != main and shows_other(unfenced(now), unfenced(main)):
            shown_other[value] = (main, now)
    assert shown_other == {}


@pytest.mark.parametrize(
    ("value", "values"), [(value, values) for value, (values, _) in SHOWS_OTHER.items()]
)
def test_a_listed_difference_shows_what_main_hid_but_no_held_value(
    value: str, values: tuple[str, ...]
) -> None:
    with holding(HeldSecrets(values)):
        main, now = main_name(value), name(value, Declared())
    assert main == fence("kuma", "monitor.name", REDACTED)
    assert shows_other(unfenced(now), unfenced(main))
    assert [f for v in values for f in written_forms(v) if f in unfenced(now)] == []


def test_a_search_compiles_inside_its_lookahead_at_the_depth_where_it_just_fits() -> None:
    # The search is compiled with a lookahead around it, deeper by a level or two than the trie
    # alone: one that just fits alone must not be returned and then fail there (#352). The depth
    # that is is found here, for the stack this runs at.
    def forms(depth: int) -> list[str]:
        return ["9" * n for n in range(4, depth)]

    def fits(depth: int) -> bool:
        try:
            re.compile(_alternatives(forms(depth), lambda char: char, ""))
        except RecursionError:
            return False
        return True

    low, high = 100, 2000
    while high - low > 1:
        middle = (low + high) // 2
        low, high = (middle, high) if fits(middle) else (low, middle)
    for depth in range(low - 3, low + 2):
        found = _search(forms(depth), lambda char: char, "", re.NOFLAG, "(?<![a-z])")
        re.compile(f"(?=((?<![a-z]){found}))")
