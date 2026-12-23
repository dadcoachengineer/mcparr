"""The four abilities a kind needs before Docker and autobrr move to the shared masker (#333, steps
6 and 7). No kind uses them yet, and no output changes.

A. ``then=fn``: a pass of the kind's own that runs on the masker's answer and may only replace runs
   by markers. What it gives is checked.
B. ``Literal(..., anywhere=True)``: found inside a word though under 8 characters and no credential.
C. ``Literal(..., digits_after=True)``: a short value found before digits, as autobrr found a nick.
D. ``text(..., edge="start" | "end")``: the part of a held value at an edge of a text goes.

The yardsticks are the kinds' own rules today and the redactor (``test_abilities_kinds``); the rows
here are written by hand.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable

import pytest

from mcparr.kinds import common
from mcparr.kinds.common import text
from mcparr.safety import markers
from mcparr.safety.masker import Category, Declared, Literal, Masker, mask, mask_text
from mcparr.safety.redact import (
    REDACTED,
    REDACTED_HOST,
    HeldSecrets,
    holding,
    redact,
    shows_other,
    trim_held,
)

NO_VALUES = Declared()
HOST = "corp-gw"


def hide_host(value: str) -> str:
    return value.replace(HOST, REDACTED_HOST)


# --- A: then ---------------------------------------------------------------------------------


def test_a_pass_that_replaces_a_run_by_a_marker_is_kept() -> None:
    assert mask("dial corp-gw failed", NO_VALUES, then=hide_host) == "dial [REDACTED-HOST] failed"


def test_a_pass_that_changes_nothing_gives_the_masked_text() -> None:
    assert mask("dial corp-gw failed", NO_VALUES, then=lambda t: t) == "dial corp-gw failed"


@pytest.mark.parametrize(
    "bad",
    [
        pytest.param(lambda t: t.replace("failed", "FAILED"), id="a character that is not there"),
        pytest.param(lambda t: t.replace("dial corp-gw", "corp-gw dial"), id="reordered"),
        pytest.param(lambda t: t.replace("corp-gw", "[REDACTED-FOO]"), id="another marker"),
        pytest.param(lambda t: t.replace("dial ", ""), id="a run taken out, no marker"),
        pytest.param(lambda t: t.replace(" ", "  "), id="white space added"),
        pytest.param(lambda t: t + " corp", id="text added"),
        pytest.param(lambda t: f"{t} [REDACTED]", id="a marker added at the end"),
    ],
)
def test_a_pass_that_shows_anything_new_gets_the_whole_text_masked(
    bad: Callable[[str], str],
) -> None:
    value = "dial corp-gw failed"
    assert mask(value, NO_VALUES, then=bad) is None
    assert text("svc", "f", value, declared=NO_VALUES, then=bad) == (
        f"<<untrusted:svc.f>>{REDACTED}<</>>"
    )


def test_a_pass_may_not_bring_back_what_the_masker_hid() -> None:
    held = HeldSecrets(["fake-api-key-0000"])
    value = "key fake-api-key-0000 at corp-gw"
    with holding(held):
        assert mask(value, NO_VALUES, then=hide_host) == "key [REDACTED] at [REDACTED-HOST]"
        assert (
            mask(value, NO_VALUES, then=lambda t: t.replace(REDACTED, "fake-api-key-0000")) is None
        )
        assert mask(value, NO_VALUES, then=lambda t: t.replace(REDACTED, "")) is None


def test_the_pass_reads_the_answer_picked_and_the_last_step_runs_after_it() -> None:
    # The step takes a password into the marker of the host that follows it: the marker the pass
    # wrote, so the pass runs before the step, and the step is the last operation on the answer.
    value = "user:p!w@corp-gw refused"
    assert "p!w" not in str(mask(value, NO_VALUES, then=hide_host))
    assert "p!w" in str(hide_host(str(mask(value, NO_VALUES))))


def test_the_pass_sees_what_a_value_the_call_holds_became() -> None:
    seen: list[str] = []

    def spy(value: str) -> str:
        seen.append(value)
        return value

    with holding(HeldSecrets(["fake-api-key-0000"])):
        mask_text("a fake-api-key-0000 b", then=spy)
    assert seen == ["a [REDACTED] b"]


def test_the_cut_to_length_is_after_the_pass_and_reaches_no_value_a_pick_missed() -> None:
    # The pass shortens the text, so a cut to length reaches further into it than the masker's own
    # answer: the value at the cut was found in the whole text before, and is one marker the cut
    # never splits (#379).
    key = "fake-api-key-0000"
    value = f"{'corp-gw ' * 12}{key} tail"
    with holding(HeldSecrets([key])):
        shown = text("svc", "f", value, max_length=60, declared=NO_VALUES, then=hide_host)
    assert shown is not None
    for size in range(len(key) - 2):
        assert key[: size + 3] not in shown, shown


def test_the_pass_takes_the_markers_the_numbering_reads() -> None:
    literals = (Literal("jdoe", Category.USER_NAME),)
    declared = Declared(literals)
    with markers.numbering(markers.Table()) as call:
        shown = text("svc", "f", "jdoe at corp-gw jdoe", declared=declared, then=hide_host)
        assert shown is not None
        done = markers.Finisher(call).rewrite(shown)
    assert "jdoe" not in done
    assert done.count("[REDACTED-USER-1]") == 2
    assert "[REDACTED-HOST]" in done


def test_the_pass_is_for_the_masker_only() -> None:
    with pytest.raises(ValueError, match="shared masker"):
        text("never_moved", "f", "x", then=hide_host)
    with pytest.raises(ValueError, match="shared masker"):
        text("never_moved", "f", "x", edge="start")


# --- B: anywhere -----------------------------------------------------------------------------


def lit(value: str, **flags: bool) -> Declared:
    return Declared((Literal(value, Category.ADDRESS, **flags),))


def test_a_short_value_is_found_only_as_a_word_unless_asked() -> None:
    assert mask("xabcdy abcd", lit("abcd")) == "xabcdy [REDACTED]"
    assert mask("xabcdy abcd", lit("abcd", anywhere=True)) == "x[REDACTED]y [REDACTED]"


@pytest.mark.parametrize("value", ["a", "ab", "abc", "abcd", "abcdefg"])
def test_a_value_asked_for_anywhere_is_found_inside_a_word_from_one_character(value: str) -> None:
    assert mask(f"x{value}y", lit(value, anywhere=True)) == "x[REDACTED]y"


def test_a_value_asked_for_anywhere_is_found_in_each_written_form() -> None:
    declared = lit("irc-a", anywhere=True)
    for form in ("IRC-A", "irc%2Da", "irc&#45;a", "irc\\u002da", "ir\u200bc-a"):
        assert mask(f"x{form}y", declared) == "x[REDACTED]y", form


def test_a_value_found_anywhere_has_its_own_category_and_a_shown_category_is_not_looked_for() -> (
    None
):
    declared = Declared((Literal("abcd", Category.IRC_NICK, anywhere=True),))
    (span,) = declared.masker().spans("xabcdy")
    assert span.category is Category.IRC_NICK
    shown = frozenset({Category.IRC_NICK})
    assert mask("xabcdy", declared, shown=shown) == "xabcdy"


# --- C: digits_after -------------------------------------------------------------------------

NICK = Declared((Literal("bob", Category.IRC_NICK, digits_after=True),))


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        ("bob", "[REDACTED]"),
        ("bob12", "[REDACTED]12"),
        ("bob007 x", "[REDACTED]007 x"),
        ("Bob2", "[REDACTED]2"),
        ("BOB_0", "[REDACTED]_0"),
        ("bob_", "[REDACTED]_"),
        ("bob-12", "[REDACTED]-12"),
        ("bob12.", "[REDACTED]12."),
        ("bob12_x", "[REDACTED]12_x"),
        # No word, or digits then a letter: not found, as autobrr's rule.
        ("bob12x", "bob12x"),
        ("bobx", "bobx"),
        ("xbob", "xbob"),
        ("1bob", "1bob"),
        ("9bob12", "9bob12"),
        # The neighbours are ASCII letters and digits only, as autobrr read them.
        ("\u00e9bob12", "\u00e9[REDACTED]12"),
        ("bob\u00e9", "[REDACTED]\u00e9"),
        ("bob\u0661", "[REDACTED]\u0661"),
    ],
)
def test_a_short_value_is_found_before_digits_by_autobrrs_rule(value: str, shown: str) -> None:
    assert mask(value, NICK) == shown


def test_a_value_of_digits_alone_is_still_a_word_only() -> None:
    declared = Declared((Literal("443", Category.ADDRESS, digits_after=True),))
    assert mask("port 443 4430 x443", declared) == "port [REDACTED] 4430 x443"


def test_digits_after_finds_a_longer_value_before_digits_but_not_inside_a_word() -> None:
    declared = Declared((Literal("bobby", Category.IRC_NICK, digits_after=True),))
    assert mask("bobby12 xbobby bobby12x", declared) == "[REDACTED]12 xbobby bobby12x"


def test_a_value_with_both_flags_is_found_inside_a_word() -> None:
    declared = Declared((Literal("bob", Category.IRC_NICK, anywhere=True, digits_after=True),))
    assert mask("xbobx", declared) == "x[REDACTED]x"


def test_digits_after_reads_the_text_as_a_fence_shows_it() -> None:
    # U+FE0F before the nick: a fence keeps it, so it is the neighbour, and the digits are let by.
    assert mask("x\ufe0fbob12 x\ufe0fbob12x", NICK) == "x\ufe0f[REDACTED]12 x\ufe0fbob12x"
    assert mask("x\ufe0fb\u200bob12", NICK) == "x\ufe0f[REDACTED]12"
    assert mask("x\ufe0fb\u200bob12y", NICK) == "x\ufe0fbob12y"
    # U+FE0F is kept by a fence and is no letter or digit; U+200B is not shown at all.
    assert mask("bob\ufe0f12", NICK) == "[REDACTED]\ufe0f12"
    assert mask("b\u200bob\u200b12x", NICK) == "bob12x"
    assert mask("b\u200bob\u200b12", NICK) == "[REDACTED]12"


@pytest.mark.parametrize("before", ["", "x", "7", "_", "-", "\u00e9", " ", "\u0661"])
@pytest.mark.parametrize("after", ["", "1", "12", "_", "_0", "x", "1x", "\u00e9", "\u0661", "-3"])
def test_the_masker_finds_a_nick_where_autobrrs_pattern_does(before: str, after: str) -> None:
    # autobrr's rule for a value under 4 characters (the first autobrr kind's ``_secret_pattern``).
    pattern = re.compile(r"(?<![A-Za-z0-9])bob(?=[0-9]*+(?![A-Za-z0-9]))", re.IGNORECASE)
    value = f"{before}bob{after}"
    today = pattern.sub(REDACTED, value)
    assert mask(value, NICK) == today


def test_a_value_found_before_digits_has_its_own_category_and_a_number() -> None:
    declared = Declared((Literal("bob", Category.USER_NAME, digits_after=True),))
    (span,) = declared.masker().spans("bob12")
    assert (span.start, span.end, span.category) == (0, 3, Category.USER_NAME)
    with markers.numbering(markers.Table()) as call:
        shown = text("svc", "f", "bob12 and Bob", declared=declared)
        assert shown is not None
        done = markers.Finisher(call).rewrite(shown)
    assert done == "<<untrusted:svc.f>>[REDACTED-USER-1]12 and [REDACTED-USER-1]<</>>"


@pytest.mark.parametrize("first", [True, False])
def test_a_value_declared_twice_is_found_as_the_wider_of_the_two(first: bool) -> None:
    flags = [{"anywhere": True}, {}]
    declared = Declared(
        tuple(Literal("abcd", Category.ADDRESS, **f) for f in flags[:: 1 if first else -1])
    )
    assert mask("xabcdy", declared) == "x[REDACTED]y"
    both = [{"digits_after": True}, {}]
    nicks = Declared(
        tuple(Literal("bob", Category.IRC_NICK, **f) for f in both[:: 1 if first else -1])
    )
    assert mask("bob12 xbob", nicks) == "[REDACTED]12 xbob"


def test_a_literal_declared_without_flags_is_what_it_was() -> None:
    assert Literal("x", Category.ADDRESS) == Literal("x", Category.ADDRESS, False, False)
    assert mask("bob12 bob", Declared((Literal("bob", Category.IRC_NICK),))) == "bob12 [REDACTED]"


# --- D: edge ---------------------------------------------------------------------------------

KEY = "fake-api-key-0000"
ZWSP = "\u200b"


def edged(value: str, edge: str, *held: str, least: int = 3, users: tuple[str, ...] = ()) -> str:
    values = HeldSecrets([*held, *users], watch=users, user_names=users)
    with holding(values):
        return str(mask(value, NO_VALUES, edge=edge, edge_least=least))  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        ("key-0000 x", "[REDACTED] x"),
        ("y-0000 x", "[REDACTED] x"),
        ("-0000", "[REDACTED]"),
        ("0000 x", "[REDACTED] x"),
        ("000 x", "[REDACTED] x"),
        ("00 x", "00 x"),
        ("KEY-0000 x", "[REDACTED] x"),
        ("ke y-0000 x", "ke y-0000 x"),
        ("a key-0000", "a key-0000"),
    ],
)
def test_the_end_of_a_value_at_the_start_goes(value: str, shown: str) -> None:
    assert edged(value, "start", KEY) == shown


@pytest.mark.parametrize(
    ("value", "shown"),
    [
        ("x fake-a", "x [REDACTED]"),
        ("x fak", "x [REDACTED]"),
        ("x FAKE-API-KE", "x [REDACTED]"),
        ("x fa", "x fa"),
        ("fake-api-key-000", "[REDACTED]"),
        ("fake-api-key-0000", "[REDACTED]"),
        ("fak e x", "fak e x"),
        ("fake-a b", "fake-a b"),
    ],
)
def test_the_start_of_a_value_at_the_end_goes(value: str, shown: str) -> None:
    assert edged(value, "end", KEY) == shown


def test_the_least_is_how_much_of_a_value_must_be_there() -> None:
    assert edged("x fa", "end", KEY, least=1) == "x [REDACTED]"
    assert edged("x fa", "end", KEY, least=3) == "x fa"
    assert edged("key-0000 x", "start", KEY, least=7) == "[REDACTED] x"
    assert edged("y-0000 x", "start", KEY, least=7) == "y-0000 x"
    assert edged("0 x", "start", KEY, least=1) == "[REDACTED] x"
    assert edged("0 x", "start", KEY) == "0 x"
    assert edged("0", "start", KEY, least=1) == "[REDACTED]"


def test_nothing_goes_without_an_edge_or_at_the_wrong_one() -> None:
    with holding(HeldSecrets([KEY])):
        assert mask("key-0000 x fake-a", NO_VALUES) == "key-0000 x fake-a"
    assert edged("key-0000 x", "end", KEY) == "key-0000 x"
    assert edged("x fake-a", "start", KEY) == "x fake-a"


def test_an_edge_that_is_neither_start_nor_end_is_refused() -> None:
    with pytest.raises(ValueError, match="start"):
        Declared().masker().spans("x", "middle")  # type: ignore[arg-type]


# Each way an app writes a value, cut so that the end of it starts the text (the same text, ended,
# for the start of it). ``cut`` is how many characters of the value are gone, or all but ``cut``.
SECRET = "S3cr3t-Pass9"


def written(form: str, value: str = SECRET) -> str:
    """``value`` in one written form."""
    return {
        "plain": value,
        "upper": value.upper(),
        "percent": "".join(f"%{b:02X}" for b in value.encode()),
        "percent lower": "".join(f"%{b:02x}" for b in value.encode()),
        "percent plus": value.replace("-", "%2D"),
        "json": "".join(f"\\u{ord(c):04x}" for c in value),
        "html decimal": "".join(f"&#{ord(c)};" for c in value),
        "html hex": "".join(f"&#x{ord(c):x};" for c in value),
        "html hex upper": "".join(f"&#X{ord(c):X};" for c in value),
        "html padded": "".join(f"&#{'0' * 12}{ord(c)};" for c in value),
        "html hex padded": "".join(f"&#x{'0' * 12}{ord(c):x};" for c in value),
        "html no semicolon": "".join(f"&#{ord(c)}" for c in value),
        "zero width": ZWSP.join(value) + ZWSP * 3,
        "soft hyphen": "\u00ad".join(value),
        "variation": "\ufe0f".join(value),
    }[form]


FORM_NAMES = [
    "plain", "upper", "percent", "percent lower", "percent plus", "json", "html decimal",
    "html hex", "html hex upper", "html padded", "html hex padded", "html no semicolon",
    "zero width", "soft hyphen", "variation",
]  # fmt: skip


@pytest.mark.parametrize("form", FORM_NAMES)
@pytest.mark.parametrize("gone", [1, 4, 8])
def test_the_end_of_a_value_in_any_written_form_goes_from_the_start(form: str, gone: int) -> None:
    rest = SECRET[gone:]
    value = written(form, rest) if form != "percent plus" else rest.replace("-", "%2D")
    assert edged(f"{value} x", "start", SECRET) == "[REDACTED] x", form


@pytest.mark.parametrize("form", FORM_NAMES)
@pytest.mark.parametrize("kept", [3, 6, 11])
def test_the_start_of_a_value_in_any_written_form_goes_from_the_end(form: str, kept: int) -> None:
    head = written(form, SECRET[:kept])
    assert edged(f"x {head}", "end", SECRET) == "x [REDACTED]", form


def test_the_part_at_an_edge_is_found_through_a_run_of_padding_of_any_length() -> None:
    # The reference holds as many zeros as the masker decodes (16 digits): the part is read in the
    # text with the reference decoded, not in a stretch of the text as long as a form of the value.
    for zeros in (0, 1, 14):
        ref = "&#" + "0" * zeros + str(ord("S")) + ";"
        tail = "&#" + "0" * zeros + str(ord("P")) + ";"
        shown = edged(f"{ref}3cr3t-Pass9 x", "start", SECRET)
        assert shown == "[REDACTED] x", zeros
        assert edged(f"x S3cr3t-{tail}", "end", SECRET) == "x [REDACTED]", zeros


def test_the_part_at_an_edge_is_found_through_a_run_of_hidden_characters_of_any_length() -> None:
    for run in (1, 50, 5000):
        hidden = ZWSP * run
        assert edged(f"3cr{hidden}3t-Pass9 x", "start", SECRET) == "[REDACTED] x"
        assert edged(f"x S3c{hidden}r3t-", "end", SECRET) == "x [REDACTED]"
        assert edged(f"{hidden}3cr3t-Pass9 x", "start", SECRET) == "[REDACTED] x"


@pytest.mark.parametrize("cut", range(1, 8))
def test_a_value_with_accents_cut_anywhere_is_trimmed_as_composed_and_as_decomposed(
    cut: int,
) -> None:
    value = "Caf\u00e9-P\u00e4ss"
    for form in ("NFC", "NFD"):
        import unicodedata

        shown = unicodedata.normalize(form, value)
        # The end of the value in either composition, cut between a letter and its accent too.
        assert edged(f"{shown[cut:]} x", "start", value) == (
            "[REDACTED] x" if len(shown) - cut >= 3 else f"{shown[cut:]} x"
        ), (form, cut)
        assert edged(f"x {shown[: len(shown) - cut]}", "end", value) == (
            "x [REDACTED]" if len(shown) - cut >= 3 else f"x {shown[: len(shown) - cut]}"
        ), (form, cut)


def test_a_cut_inside_a_character_leaves_replacement_characters_that_go_with_the_part() -> None:
    value = "fakeSecr\u00ffP\u00e4ssw0rd"
    raw = value.encode()
    inside = raw.index("\u00ff".encode()) + 1
    start = raw[inside:].decode("utf-8", "replace")
    end = raw[:inside].decode("utf-8", "replace")
    assert start.startswith("\ufffd")
    assert edged(f"{start} x", "start", value) == "[REDACTED] x"
    assert edged(f"x {end}", "end", value) == "x [REDACTED]"


@pytest.mark.parametrize(
    ("value", "edge", "shown"),
    [
        # A cut inside a character reference, a JSON escape or a percent escape.
        ("115;3cr3t-Pass9 x", "start", "[REDACTED] x"),
        ("x73;3cr3t-Pass9 x", "start", "[REDACTED] x"),
        ("u0053 3cr3t-Pass9 x", "start", "u0053 3cr3t-Pass9 x"),
        ("u00533cr3t-Pass9 x", "start", "[REDACTED] x"),
        ("0053cr3t-Pass9 x", "start", "[REDACTED] x"),
        ("3cr3t-Pass9", "start", "[REDACTED]"),
        ("x S3cr3t-Pa&#115", "end", "x [REDACTED]"),
        ("x S3cr3t-Pa&#11", "end", "x [REDACTED]"),
        ("x S3cr3t-Pa&#", "end", "x [REDACTED]"),
        ("x S3cr3t-Pa%7", "end", "x [REDACTED]"),
        ("x S3cr3t-Pa\\u00", "end", "x [REDACTED]"),
        ("x S3cr3t-Pa\\", "end", "x [REDACTED]"),
        ("x S3cr3t-Pa&am", "end", "x [REDACTED]"),
    ],
)
def test_a_cut_inside_an_escape_does_not_keep_a_part_of_the_value(
    value: str, edge: str, shown: str
) -> None:
    assert edged(value, edge, SECRET) == shown


def test_an_edge_found_in_a_decoded_view_hides_from_the_edge_of_the_text() -> None:
    assert edged("%33cr%33t-Pass9 more", "start", SECRET) == "[REDACTED] more"
    assert edged("more S3cr3t-%50a%73", "end", SECRET) == "more [REDACTED]"


def test_the_masker_hides_the_edge_of_every_category_of_held_and_declared_value() -> None:
    # A credential, a held user name and a declared value of each other category.
    for category in Category:
        declared = Declared((Literal("example-value", category),))
        shown: frozenset[Category] = frozenset()
        assert mask("lue x", declared, edge="start", shown=shown) == "[REDACTED] x", category
        assert mask("x examp", declared, edge="end", shown=shown) == "x [REDACTED]", category
    assert edged("sername x", "start", users=("fakeuser01",)) == "sername x"
    assert edged("ser01 x", "start", users=("fakeuser01",)) == "[REDACTED] x"
    assert edged("x fakeu", "end", users=("fakeuser01",)) == "x [REDACTED]"
    # Found as the redactor finds a user name: in the case it was written, or all one case.
    assert edged("SER01 x", "start", users=("fakeuser01",)) == "[REDACTED] x"
    assert edged("Ser01 x", "start", users=("fakeuser01",)) == "Ser01 x"


def test_the_edge_of_a_kind_that_has_moved_goes_too(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common, "_MASKER_KINDS", {"moved"})
    with holding(HeldSecrets([KEY])):
        assert (
            text("moved", "f", "key-0000 x", edge="start")
            == "<<untrusted:moved.f>>[REDACTED] x<</>>"
        )
        assert (
            text("moved", "f", "x fake-a", edge="end") == "<<untrusted:moved.f>>x [REDACTED]<</>>"
        )
        assert text("moved", "f", "key-0000 x") == "<<untrusted:moved.f>>key-0000 x<</>>"
        assert text("moved", "f", "a corp-gw", then=hide_host) == (
            "<<untrusted:moved.f>>a [REDACTED-HOST]<</>>"
        )


def test_what_a_fence_keeps_after_the_part_goes_with_it() -> None:
    # U+FE0F is shown by a fence and read as not there by the masker: the part reaches the end.
    assert edged("x fake-a\ufe0f", "end", KEY) == "x [REDACTED]"
    assert edged("\ufe0fkey-0000 x", "start", KEY) == "[REDACTED] x"


def test_a_category_the_policy_shows_is_not_trimmed_at_an_edge() -> None:
    declared = Declared((Literal("example-value", Category.ADDRESS),))
    shown = frozenset({Category.ADDRESS})
    assert mask("lue x", declared, edge="start", shown=shown) == "lue x"
    credential = Declared((Literal("example-value", Category.CREDENTIAL),))
    assert mask("lue x", credential, edge="start", shown=shown) == "[REDACTED] x"


def test_a_credential_in_base64_cut_at_an_edge_goes() -> None:
    import base64

    encoded = base64.b64encode(f"user:{KEY}".encode()).decode()
    assert edged(f"{encoded[7:]} x", "start", KEY) == "[REDACTED] x"
    assert edged(f"x {encoded[:-7]}", "end", KEY) == "x [REDACTED]"


def test_the_edge_shows_nothing_that_trim_held_hides_today() -> None:
    values = HeldSecrets([KEY, "plex", "admin"], watch=["admin"], user_names=["admin"])
    lines = [
        "key-0000 refused", "ex and more", "min console", "x fake-api-key-00", "x ple", "admin",
        "y-0000", "fake-api-key-0000-x", "lex", "x fake-api-key-0000 y-0000", "Admin console",
    ]  # fmt: skip
    with holding(values):
        for line in lines:
            for edge in ("start", "end"):
                today = redact(trim_held(line, start=edge == "start", end=edge == "end", least=3))
                ours = str(mask(line, NO_VALUES, edge=edge))
                assert not shows_other(ours, today), (line, edge, ours, today)


def test_a_cut_to_length_after_the_edge_reaches_no_part_of_a_value() -> None:
    # A hex run takes less room once masked, so a cut to length reaches the end of the text, where
    # the part of the value is (#379). It was found in the whole text before the cut.
    run = "0123456789abcdef" * 20
    value = f"{run} login {KEY[:5]}"
    with holding(HeldSecrets([KEY])):
        shown = text("svc", "f", value, max_length=40, declared=NO_VALUES, edge="end")
    assert shown is not None
    assert "fake" not in shown
    assert shown.endswith("[REDACTED]<</>>")


# --- the time ---------------------------------------------------------------------------------


def _best(call: Callable[[], object], runs: int = 3) -> float:
    best = float("inf")
    for _ in range(runs):
        start = time.perf_counter()
        call()
        best = min(best, time.perf_counter() - start)
    return best


def _many(count: int) -> list[str]:
    return [f"value-{n:05d}-fake" for n in range(count)]


@pytest.mark.timing
def test_an_edge_costs_what_trim_held_and_the_redactor_cost_with_many_values() -> None:
    # 1,000 values and 1 MB (#336): today a kind trims, then redacts. The edge, which the masker
    # finds in every view of the text, takes about the same: under twice as long.
    values = _many(1000)
    body = "The quick brown fox jumps over the lazy dog. "
    start_text = f"ue-00500-fake {body * 5_000} value-0050"
    # The redactor reads no more than 65,536 characters, so the end of a longer text is gone.
    end_text = f"ue-00500-fake {body * 1_300} value-0050"
    with holding(HeldSecrets(values)):

        def today(value: str, *, start: bool) -> str:
            return redact(trim_held(value, start=start, end=not start, least=3))

        for edge, value in (("start", start_text), ("end", end_text)):
            mask_text(value, edge=edge)  # type: ignore[arg-type]
            before = _best(lambda: today(value, start=edge == "start"), runs=2)  # noqa: B023
            ours = _best(lambda: mask_text(value, edge=edge), runs=2)  # type: ignore[arg-type]  # noqa: B023
            assert mask_text(value, edge=edge) != mask_text(value)  # type: ignore[arg-type]
            assert ours <= 2 * before, (edge, before, ours)


@pytest.mark.timing
@pytest.mark.parametrize("edge", ["start", "end"])
def test_the_time_of_an_edge_grows_in_line_with_the_length(edge: str) -> None:
    unit = "&#x53;&#51;&#99;" + ZWSP * 5 + "%72%33%74 "
    with holding(HeldSecrets([SECRET])):
        short = _best(lambda: mask_text(unit * 3_000, edge=edge))  # type: ignore[arg-type]
        long = _best(lambda: mask_text(unit * 12_000, edge=edge))  # type: ignore[arg-type]
    assert long <= 6 * max(short, 0.005), (short, long)


@pytest.mark.timing
@pytest.mark.parametrize("cut", ["115;", "&#" + "1" * 50_000])
def test_a_text_that_is_all_one_escape_is_read_once_for_each_edge(cut: str) -> None:
    with holding(HeldSecrets([SECRET])):
        start = _best(lambda: mask_text(cut * 2 + " S3c" * 10_000, edge="start"), runs=2)
        end = _best(lambda: mask_text("S3c " * 10_000 + cut * 2, edge="end"), runs=2)
    assert start < 5, start
    assert end < 5, end


# --- the masker is as it was -------------------------------------------------------------------


def test_a_masker_made_without_the_new_flags_finds_what_it_did() -> None:
    declared = Declared((Literal("abcd", Category.ADDRESS), Literal("bob", Category.IRC_NICK)))
    assert isinstance(declared.masker(), Masker)
    assert mask("xabcdy abcd bob12 bob", declared) == "xabcdy [REDACTED] bob12 [REDACTED]"
