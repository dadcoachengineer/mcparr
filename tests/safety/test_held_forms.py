"""More forms of a held value, and a held-value search bounded on many values (#134).

Each expected form is written out by hand from the encoder's documentation or source (cited in
``redact._forms``), not computed by the code under test.
"""

from __future__ import annotations

import contextvars
import json
import re
import time
import unicodedata
from collections.abc import Callable
from urllib.parse import quote, quote_plus

import anyio
import pytest
from time_limit import within

from mcparr import service
from mcparr.kinds import common, docker, tdarr
from mcparr.kinds.autobrr import (
    MAX_ERRORS,
    _error_as_before,
    _errors,
    _looser,
    _shows_other,
    _unfenced,
)
from mcparr.safety.fence import MARKUP_ESCAPES, clean_text, strip_invisible
from mcparr.safety.redact import (
    HELD_MARK,
    REDACTED,
    HeldSecrets,
    _views,
    bounded,
    cut_held,
    held_bounded,
    holding,
    redact,
    redact_as_before,
    scrub_held,
    shows_more,
    shows_other,
    trim_held,
)

AWKWARD = 'p<a"ss&w\\ord/é+1'
SPACED = "fake pass!(9)*'x"
ZWSP = "\u200b"


@pytest.mark.parametrize(
    ("value", "written"),
    [
        # .NET HttpUtility.UrlEncode: lower-case hex, a space as "+", "!*()" kept.
        (AWKWARD, "p%3ca%22ss%26w%5cord%2f%c3%a9%2b1"),
        # The same with upper-case hex: .NET WebUtility.UrlEncode.
        (SPACED, "fake+pass!(9)*%27x"),
        # Python's quote(safe="") of a mixed-case value, in lower-case hex.
        ("Ab/cd+Ef9", "Ab%2fcd%2bEf9"),
        # Go's url.PathEscape: "$&+:=@" kept, a space as %20.
        (AWKWARD, "p%3Ca%22ss&w%5Cord%2F%C3%A9+1"),
        ("fake user:pass@x y", "fake%20user:pass@x%20y"),
        # JavaScript's encodeURIComponent: "!~*'()" kept.
        (SPACED, "fake%20pass!(9)*'x"),
        # Percent-encoded twice, as a URL inside a URL's query.
        (AWKWARD, "p%253Ca%2522ss%2526w%255Cord%252F%25C3%25A9%252B1"),
        (AWKWARD, "p%253ca%2522ss%2526w%255cord%252f%25c3%25a9%252b1"),
        # Go's encoding/json: "<", ">", "&" as lower-case \u escapes; "é", "/", "+" as they are.
        (AWKWARD, 'p\\u003ca\\"ss\\u0026w\\\\ord/é+1'),
        ("fake\u2028line>x", "fake\\u2028line\\u003ex"),
        # .NET System.Text.Json: < > & ' " + ` and non-ASCII as upper-case \u escapes.
        (AWKWARD, "p\\u003Ca\\u0022ss\\u0026w\\\\ord/\\u00E9\\u002B1"),
        ("it's`fake`9", "it\\u0027s\\u0060fake\\u00609"),
        ("fake\U0001f511key9", "fake\\uD83D\\uDD11key9"),
        # Markup: Python's html.escape, Go's html.EscapeString, .NET's WebUtility.HtmlEncode.
        (AWKWARD, "p&lt;a&quot;ss&amp;w\\ord/é+1"),
        (AWKWARD, "p&lt;a&#34;ss&amp;w\\ord/é+1"),
        (AWKWARD, "p&lt;a&quot;ss&amp;w\\ord/&#233;+1"),
        ("it's fake9", "it&#x27;s fake9"),
        ("it's fake9", "it&#39;s fake9"),
        # Unicode's decomposed form of a composed value, and the other way round.
        ("passwörd99", unicodedata.normalize("NFD", "passwörd99")),
        (unicodedata.normalize("NFD", "passwörd99"), "passwörd99"),
    ],
)
def test_a_held_value_is_removed_as_more_encoders_write_it(value: str, written: str) -> None:
    held = HeldSecrets([value])
    assert held.scrub(f"login failed for {written} here") == f"login failed for {REDACTED} here"
    with holding(held):
        assert redact(f"login failed for {written} here") == f"login failed for {REDACTED} here"


def _forms_before(value: str) -> set[str]:
    """_forms as it was before #134's encodings: each of these is still held."""
    written = {
        form
        for base in {value, strip_invisible(value), clean_text(value)}
        for form in (
            base,
            json.dumps(base)[1:-1],
            json.dumps(base, ensure_ascii=False)[1:-1],
            quote(base, safe=""),
            quote(base),
            quote_plus(base, safe=""),
        )
    }
    escaped = written | {form.translate(MARKUP_ESCAPES) for form in written}
    return {f for form in escaped for f in (form, form.upper(), form.lower()) if f}


@pytest.mark.parametrize(
    "value",
    [AWKWARD, SPACED, "correct horse battery", "Ab/cd+Ef9", "fake\u00adsoft\u200bhyphen", "ß9Σx"],
)
def test_every_form_held_before_is_still_found(value: str) -> None:
    held = HeldSecrets([value])
    for form in _forms_before(value):
        assert held.scrub(f"x {form} y") == f"x {REDACTED} y", form


def test_a_value_with_no_ascii_letter_or_digit_is_still_found() -> None:
    held = HeldSecrets(["пароль!", "fake-other-0000"])
    assert held.scrub("x пароль! y") == f"x {REDACTED} y"
    assert held.scrub("x %D0%BF%D0%B0%D1%80%D0%BE%D0%BB%D1%8C%21 y") == f"x {REDACTED} y"


def test_a_form_is_found_in_any_case_its_key_is_written() -> None:
    # Each value is looked for only where its longest letter-and-digit run is: in any case.
    held = HeldSecrets(["Fake-Key-0000"])
    assert held.scrub("x FAKE-KEY-0000 y") == f"x {REDACTED} y"
    assert held.scrub("x fake-key-0000 y") == f"x {REDACTED} y"
    assert held.scrub("x fake-key-0001 y") == "x fake-key-0001 y"


def _best_of_three(run: Callable[[], object]) -> float:
    times = []
    for _ in range(3):
        start = time.perf_counter()
        run()
        times.append(time.perf_counter() - start)
    return min(times)


@pytest.mark.timing
def test_many_held_values_cost_little_more_than_the_one_a_line_holds() -> None:
    # Before, each line holding one value was searched with every form of every value at every
    # place: about ten times the cost of the one value alone, with 180 values.
    others = [f"fake-key-{i:04d}-{'0123456789abcdef'[i % 16] * 6}" for i in range(180)]
    target = "Fake!Pass#77/x+y"
    line = ("frame= 1234 fps= 56 time=00:01:23.45 /media/tv/Show.S01E02.1080p.mkv " * 30)[:1000]
    lines = [f"{line} {target} {line}"] * 1000
    alone, everything = HeldSecrets([target]), HeldSecrets([target, *others])
    assert everything.scrub(lines[0]) == alone.scrub(lines[0])
    cost_alone = _best_of_three(lambda: [alone.scrub(text) for text in lines])
    cost = _best_of_three(lambda: [everything.scrub(text) for text in lines])
    assert cost < 4 * cost_alone + 0.05


def test_a_run_of_the_character_a_value_is_made_of_is_masked_whole() -> None:
    held = HeldSecrets(
        ["aaaaaaaa", *(f"aaaaaaaaaaaaaaaaaaaaaaaa-fake-{i:04d}" for i in range(180))]
    )
    assert held.scrub("x " + "a" * 65536 + " y") == f"x {REDACTED} y"
    assert held.scrub("aaaaaaab" * 3) == "aaaaaaab" * 3


@pytest.mark.timing
@pytest.mark.parametrize("hidden", [ZWSP, "\u00ad", ZWSP * 3])
def test_a_cut_through_a_value_with_a_hidden_character_leaves_no_part(hidden: str) -> None:
    value = "s3cretValue99"
    text = "x" * 10 + f"s3cret{hidden}Value99" + " tail"
    end = 10 + len(value) + len(hidden)
    with holding(HeldSecrets([value])):
        assert within(3, lambda: cut_held(text, 14)) == "x" * 10 + HELD_MARK
        assert within(3, lambda: cut_held(text, end - 5)) == "x" * 10 + HELD_MARK
        # A cut at the value's end, or past it, keeps the text, which the redactor then cleans.
        assert within(3, lambda: cut_held(text, end)) == text[:end]
        assert cut_held(text, len(text) - 2) == text[:-2]


@pytest.mark.timing
def test_a_cut_through_overlapping_values_one_with_a_hidden_character_leaves_neither() -> None:
    alpha, bravo = "alpha-fake-key", "key-bravo-fake-9"
    text = f"pre alpha-fake-key-bra{ZWSP}vo-fake-9 end"
    limit = text.index("bra") + 2
    assert within(3, lambda: HeldSecrets([alpha, bravo]).cut(text, limit)) == f"pre {REDACTED}"


def test_a_part_with_a_hidden_character_left_at_an_edge_is_trimmed() -> None:
    value = "s3cretValue99"
    with holding(HeldSecrets([value])):
        assert trim_held(f"cretVa{ZWSP}lue99 rest", start=True, least=3) == f"{HELD_MARK} rest"
        assert trim_held(f"head s3cr{ZWSP}etVal", end=True, least=3) == f"head {HELD_MARK}"
        assert trim_held("cretValue99 rest", start=True, least=3) == f"{HELD_MARK} rest"
        assert trim_held("head s3cretVal", end=True, least=3) == f"head {HELD_MARK}"
        assert trim_held("unrelated words", start=True, end=True, least=3) == "unrelated words"


def test_a_match_that_overlaps_a_held_value_is_hidden_with_it() -> None:
    import re

    secret = re.compile("irc-nickfake", re.IGNORECASE)
    with holding(HeldSecrets(["fakeuser01"])):
        assert scrub_held("a irc-nickfakeuser01 b", also=[secret]) == f"a {HELD_MARK} b"
        assert scrub_held(f"a IRC-NICK{ZWSP}fakeuser01 b", also=[secret]) == f"a {HELD_MARK} b"
        # One that does not overlap a held value is left for its own pass.
        assert scrub_held("irc-nickfake fakeuser01", also=[secret]) == f"irc-nickfake {HELD_MARK}"
    assert scrub_held("irc-nickfakeuser01", also=[secret]) == "irc-nickfakeuser01"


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


def test_a_watched_value_is_noted_when_found() -> None:
    held = HeldSecrets(["alice-fake", "s3cretValue99"], watch=["alice-fake", "not-held"])
    assert held.watch == {"alice-fake"}
    held.scrub("s3cretValue99 only")
    assert held.seen == set()
    held.scrub(f"container alice{ZWSP}-fake-plex")
    assert held.seen == {"alice-fake"}


def test_the_kept_searches_are_bounded_and_still_find_every_value() -> None:
    values = [f"fake-value-{i:04d}" for i in range(300)]
    held = HeldSecrets(values)
    for value in values:
        assert held.scrub(f"x {value} y") == f"x {REDACTED} y"
    assert 0 < len(held._searches) <= 256


def test_an_edge_shorter_than_the_least_part_is_left() -> None:
    held = HeldSecrets(["s3cretValue99"])
    assert held.trim_start("ue", least=3) == "ue"
    assert held.trim_end("s3", least=3) == "s3"
    assert HeldSecrets([]).trim_start("s3cretValue99", least=1) == "s3cretValue99"
    assert HeldSecrets([]).trim_end("s3cretValue99", least=1) == "s3cretValue99"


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


@pytest.mark.timing
def test_a_cut_steps_back_over_a_run_of_values_in_linear_time() -> None:
    # With the hidden character taken out, each value crosses the cut the one after it made:
    # every value of the text checked at each step back, a megabyte took about 3 s, so these
    # two take about 6 s.
    text = "x\u200b" + "ab" * (1 << 20)
    with holding(HeldSecrets(["abababab"])):
        assert within(3, lambda: cut_held(text, 2048)) == "x\u200b" + HELD_MARK


def test_an_also_match_that_only_touches_a_held_value_is_kept() -> None:
    held = HeldSecrets(["fakeheld01"])
    assert held.scrub("abcfakeheld01 end", "#", also=[re.compile("abc")]) == "abc# end"


def test_an_also_match_overlapping_a_held_value_past_a_shorter_one_is_masked() -> None:
    # "ke" ends before "ld01xx" starts: "ld01xx" still overlaps the held value itself.
    held = HeldSecrets(["fakeheld01"])
    also = [re.compile("ke"), re.compile("ld01xx")]
    assert held.scrub("fakeheld01xx end", "#", also=also) == "# end"


@pytest.mark.timing
@pytest.mark.parametrize(
    "values",
    [
        ["s3cretValue99", "tValue99"],
        ["s3cretValue99", "cretValu"],
        ["s3cretValue99", "Value99 tail"],
    ],
)
def test_a_cut_after_a_value_with_a_hidden_character_steps_back_once(values: list[str]) -> None:
    # The value with the hidden character in it crosses the cut; one inside it ends before it.
    text = "x" * 10 + f"s3cret{ZWSP}Value99 tail"
    assert within(3, lambda: HeldSecrets(values).cut(text, 21)) == "x" * 10 + REDACTED


NFD_HELD = unicodedata.normalize("NFD", "\u00c5ngstr\u00f6m7")


@pytest.mark.parametrize(
    ("value", "text"),
    [
        # 0.4.1 held no decomposed form: it masked the hex run, which ran into the "A" before
        # the combining ring, and showed the rest. A mark glued to the run keeps it from that.
        ("\u00c5ngstr\u00f6m7", "x&" + "deadbeef" * 5 + NFD_HELD),
        # Nor a percent-encoded-twice form: it masked the address, which ended at the "%".
        ("e\u0301clair99", "v,2001:db8::1e%25cc%2581clair99,"),
        # And the token, which started after the "%".
        ("\u2028sep9", "t %25e2%2580%25a8sep9eyJFV7rgn_DJ.J8PCgaV54bMvJQ.7uE2jXEiF&x=1"),
    ],
)
def test_a_form_held_since_0_4_1_that_would_show_what_it_hid_masks_the_text(
    value: str, text: str
) -> None:
    with holding(HeldSecrets([value])):
        assert redact(text) == REDACTED
        assert redact(scrub_held(text)) == REDACTED


def test_a_form_held_since_0_4_1_is_masked_where_it_shows_nothing_more() -> None:
    text = "login fake-user e%25cc%2581clair99 failed"
    with holding(HeldSecrets(["e\u0301clair99"])):
        assert redact(text) == f"login fake-user {REDACTED} failed"
        # And 0.4.1's own redactor finds the value only in the forms it held.
        assert redact_as_before(text) == text


def test_a_cut_that_would_show_what_0_4_1_s_cut_hid_marks_the_text() -> None:
    # 0.4.1 did not find the value with the hidden character, and masked the address's user
    # part with it; found, it leaves the ":" between two markers.
    text = "https://p@ss \u2060w0rd+\u00e9:p@ss \u2060w0rd+\u00e9@h.example/p?q=/"
    with holding(HeldSecrets(["p@ss w0rd+\u00e9"])):
        assert cut_held(text, 24) == HELD_MARK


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


def test_a_trim_that_would_show_what_0_4_1_s_trim_hid_marks_the_text() -> None:
    # 0.4.1 left the start of the value, hidden character and all, and masked the address's user
    # part with it; found, it leaves "u:" before the mark.
    with holding(HeldSecrets(["p@ss w0rd+\u00e9"])):
        assert trim_held("https://u:p@\u200bss", end=True) == HELD_MARK


def test_shows_other_is_by_character_and_by_piece_not_by_word() -> None:
    # A mark splitting a word shows no more of it; the same characters in another order do.
    assert not shows_other(f"glued{REDACTED}tail", "gluedXXtail")
    assert shows_other("ba", "ab")
    assert shows_other("abc", "ab")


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


# The Go JSON form of "&knwP": 0.4.1 did not hold it, and its mark takes the "\\" before it.
KNWP_PATH = "C:\\media\\Users\\jsmith\\u0026knwP.mkv"


@pytest.mark.parametrize(
    ("arguments", "kept"),
    [
        # 0.4.1 masked the address, which began after the form; the mark is glued to it.
        ({"q": "Fake%2526Key%253C1%253E@example.com"}, REDACTED),
        # 0.4.1 masked the token, which began after the form.
        (
            {"q": "token cafe\u0301-pass-eyJhbGciOiJIUzI1.eyJzdWIiOiIxMjM0NTY3.c2lnbmF0dXJl"},
            REDACTED,
        ),
    ],
)
def test_activity_arguments_that_would_show_what_0_4_1_hid_are_masked(
    arguments: dict[str, str], kept: str
) -> None:
    # Main hid the whole text where its answer showed what 0.4.1's forms hide, and so does this.
    held = HeldSecrets(["Fake&Key<1>", "caf\u00e9-pass"])
    shown = service._activity_arguments(held, arguments)
    assert shown == kept
    assert not shows_other(shown, redact(held.as_before.scrub(service._arguments_text(arguments))))


def test_activity_arguments_with_a_held_form_and_nothing_more_are_kept() -> None:
    held = HeldSecrets(["Fake&Key<1>"])
    shown = service._activity_arguments(held, {"q": "Fake%2526Key%253C1%253E here"})
    assert shown == f'{{"q": "{REDACTED} here"}}'


def test_a_label_and_an_error_that_would_show_what_0_4_1_hid_are_masked() -> None:
    held = HeldSecrets(["Fake&Key<1>"])
    text = "Fake%2526Key%253C1%253E@example.com"
    # Main hid each whole, as the bound did where an answer showed what 0.4.1's forms hid.
    assert service._held_label(held, text) == REDACTED
    error = service._error_result(f"no tool named {text!r}", held).content[0]
    assert getattr(error, "text", None) == REDACTED


def test_a_tdarr_file_name_never_grows_into_its_folders() -> None:
    # The mark of a form 0.4.1 did not hold takes the separator before it, so the last part
    # would run back into the folder: the bound is taken after the split (#134).
    with holding(HeldSecrets(["&knwP"])):
        assert tdarr._file_name(KNWP_PATH) == f"<<untrusted:tdarr.worker.file>>{REDACTED}<</>>"
        assert tdarr._stored_name(KNWP_PATH) == HELD_MARK


def _report(text: str) -> dict[str, object]:
    return {"text": text, "jobRecord": {"status": "Transcode error"}}


def test_a_tdarr_report_line_never_grows_into_its_folders() -> None:
    report = _report(f"error: transcode of '{KNWP_PATH}' failed\nframe= 10 fps=5\n")
    name = tdarr.ReportName(name="r", kind="transcode", job_id="j1", started=None)
    budget = [10_000]
    with holding(HeldSecrets(["&knwP"])):
        error = tdarr._report_error(report)
        job = tdarr._bounded_job_report(name, report, 5, budget)
    masked = f"<<untrusted:tdarr.report.line>>{REDACTED}<</>>"
    assert error == f"<<untrusted:tdarr.report.error>>{REDACTED}<</>>"
    assert job.lines == [masked]
    assert job.error is None
    assert job.frames is None
    # Charged as the job with 0.4.1's forms alone would be, which is more than the line given.
    before = [10_000]
    with holding(HeldSecrets(["&knwP"]).as_before):
        tdarr._bounded_job_report(name, report, 5, before)
    assert budget == before
    assert before[0] < 10_000 - len(json.dumps(masked)) - 2


def test_a_tdarr_job_error_alone_is_bounded_and_the_fallback_keeps_within_the_budget() -> None:
    # No line fits the budget left, so the error is all the job shows: it is bounded, and the
    # masked line given instead does not fit either, so none is given and nothing is charged.
    report = _report(f"error: transcode of '{KNWP_PATH}' failed\nframe= 10 fps=5\n")
    name = tdarr.ReportName(name="r", kind="transcode", job_id="j1", started=None)
    budget = [5]
    with holding(HeldSecrets(["&knwP"])):
        job = tdarr._bounded_job_report(name, report, 5, budget)
    assert job.error is None
    assert job.lines == []
    assert budget == [5]


def test_a_succeeded_tdarr_job_s_lines_are_bounded() -> None:
    # A job that succeeded has no error, so its lines are all it shows of the report.
    report = {
        "text": f"note: transcode of '{KNWP_PATH}' done\n",
        "jobRecord": {"status": "Transcode success"},
    }
    name = tdarr.ReportName(name="r", kind="transcode", job_id="j1", started=None)
    with holding(HeldSecrets(["&knwP"])):
        job = tdarr._bounded_job_report(name, report, 5, [10_000])
    assert job.error is None
    assert job.lines == [f"<<untrusted:tdarr.report.line>>{REDACTED}<</>>"]


def test_a_tdarr_job_given_leaves_no_more_budget_than_with_0_4_1_forms() -> None:
    # The new form's marker is shorter than the form 0.4.1 showed: the job given is charged what
    # 0.4.1's took, so the next job is not given room for lines 0.4.1 cut.
    report = _report("error: transcode of 'clip\\u0026knwP.mkv' failed\nframe= 10 fps=5\n")
    name = tdarr.ReportName(name="r", kind="transcode", job_id="j1", started=None)
    held = HeldSecrets(["&knwP"])
    budget, before = [10_000], [10_000]
    with holding(held):
        tdarr._bounded_job_report(name, report, 5, budget)
    with holding(held.as_before):
        tdarr._bounded_job_report(name, report, 5, before)
    assert budget == before


def test_a_tdarr_job_report_with_nothing_more_shown_is_kept() -> None:
    report = _report("error: transcode of 'clip\\u0026knwP.mkv' failed\nframe= 10 fps=5\n")
    name = tdarr.ReportName(name="r", kind="transcode", job_id="j1", started=None)
    budget = [10_000]
    with holding(HeldSecrets(["&knwP"])):
        job = tdarr._bounded_job_report(name, report, 5, budget)
    assert job.frames == 10
    assert job.lines[0] == (
        f"<<untrusted:tdarr.report.line>>error: transcode of 'clip{REDACTED}.mkv' failed<</>>"
    )
    assert budget[0] < 10_000 - sum(len(json.dumps(line)) + 2 for line in job.lines)


def test_tdarr_s_frame_count_is_not_taken_from_an_earlier_record_a_mark_left() -> None:
    # 0.4.1 read 4 frames from the last record; the mark glued to the 4 ends that record, so
    # the earlier one would be read instead (#134).
    report = _report("frame= 77 fps=1\nframe= 4\\u0026abcdefgh2 fps=1\n")
    with holding(HeldSecrets(["&abcdefgh"])):
        assert tdarr._report_decoded(report) is None
    with holding(HeldSecrets(["&abcdefgh"]).as_before):
        decoded = tdarr._report_decoded(report)
    assert decoded is not None
    assert decoded.frames == 4


def test_a_docker_line_and_health_output_are_bounded_as_returned() -> None:
    text = "x&" + "deadbeef" * 5 + NFD_HELD
    with holding(HeldSecrets(["\u00c5ngstr\u00f6m7"])):
        line = docker._line(None, f"2026-12-20T00:00:00Z {text}".encode())
        health = docker._health_message(text)
    assert line.text == f"<<untrusted:docker.log.line>>{REDACTED}<</>>"
    assert health == f"<<untrusted:docker.health.output>>{REDACTED}<</>>"


def test_a_user_name_is_not_noted_in_text_masked_whole_and_is_in_text_masked_in_words() -> None:
    # The whole text is masked, so the user name in it is not shown, and not noted (#300).
    text = "fakeuser01 x&" + "deadbeef" * 5 + NFD_HELD
    held = HeldSecrets(["\u00c5ngstr\u00f6m7", "fakeuser01"], watch=["fakeuser01"])
    with holding(held):
        assert redact(text) == REDACTED
        assert scrub_held(text) == HELD_MARK
        assert tdarr._file_name("/x/" + text) == f"<<untrusted:tdarr.worker.file>>{REDACTED}<</>>"
    assert held.seen == set()
    held = HeldSecrets(["Fake&Key<1>", "fakeuser01"], watch=["fakeuser01"])
    # Main's bound hid this whole, so does the masker, and the name in it is not noted (#300).
    whole = {"q": "fakeuser01 Fake%2526Key%253C1%253E@example.com"}
    assert service._activity_arguments(held, whole) == REDACTED
    assert held.seen == set()
    # Masked in words, the name is found, so it is noted, as where the redactor finds it.
    words = {"q": "fakeuser01 and Fake&Key<1>"}
    assert service._activity_arguments(held, words) == '{"q": "[REDACTED] and [REDACTED]"}'
    assert held.seen == {"fakeuser01"}
    held.seen.clear()
    # Shown, it is noted.
    with holding(held):
        redact("fakeuser01 here")
    assert held.seen == {"fakeuser01"}


def test_a_piece_found_only_inside_a_marker_is_shown_more() -> None:
    # "ACT" is in "[REDACTED]", but the marker shows no text: the letters beside it do not
    # make the piece.
    assert shows_other("ACT", f"{REDACTED} A C T")
    assert not shows_other("ACT", f"{REDACTED} ACT")


def test_views_of_a_long_text_are_kept_only_within_a_call() -> None:
    text = "fake\u200bvalue " * 100
    short = "fake\u200bvalue"
    assert _views(text) is not _views(text)
    with holding(HeldSecrets(["fakevalue"])):
        assert _views(text) is _views(text)
        # A short text costs little to read again, and is not kept.
        assert _views(short) is not _views(short)
    assert _views(text) is not _views(text)


@pytest.mark.parametrize(
    ("held", "raw"),
    [
        # A trim finds the end of a form 0.4.1 did not hold, and its mark keeps the address
        # after it from being masked.
        (
            ["caf\u00e9-pass", "x\u2029y"],
            b"2581-passeyJ5garyEpy6d.ARRc8DvZqY6toSm.B9noE&x%e2%80%a9y2001:db8::1e,",
        ),
        # A value found with the hidden character taken out, which 0.4.1 did not find.
        (
            ["a$b!c*(d)"],
            (
                "24b%2521c%252A%2528d%2529eyJsS8VnF2a.dtK9xqB1g-.ogJ9KQYfe80::1%eth0eyJKdFy%"
                "a$b!c*(d).fdcc67b&a$b!c\ufeff*(d)2001:db8::1e"
            ).encode(),
        ),
    ],
)
def test_a_docker_line_is_bounded_where_a_trim_or_a_hidden_character_differs(
    held: list[str], raw: bytes
) -> None:
    with holding(HeldSecrets(held)):
        line = docker._line(None, raw, first=True)
    assert line.text == f"<<untrusted:docker.log.line>>{REDACTED}<</>>"


def test_an_autobrr_overlap_0_4_1_did_not_mask_is_bounded() -> None:
    # The secret overlaps the held value, and is masked with it; the token after it, which
    # 0.4.1 masked whole, would show its end.
    text = "token a$b!c*(d)eyJ0s38kTesd4ouNA.YYgDka-33AUWA.R"
    with holding(HeldSecrets(["a$b!c*(d)"])):
        assert _errors("network.error", [text], ["c*(d)e"]) == [
            f"<<untrusted:autobrr.network.error>>{REDACTED}<</>>"
        ]


def test_a_kind_text_cut_after_a_new_form_is_bounded() -> None:
    # The new form's marker is shorter than the form 0.4.1 showed, so the cut to length would
    # show more of the words after it than 0.4.1's text did: the whole text is masked.
    value = "note caf&#233;-pass " + "word " * 80
    with holding(HeldSecrets(["caf\u00e9-pass"])):
        assert common.text("svc", "note", value) == f"<<untrusted:svc.note>>{REDACTED}<</>>"


def test_a_docker_line_cut_after_a_new_form_is_bounded() -> None:
    raw = ("2024-01-01T00:00:00.000000000Z note caf&#233;-pass " + "word " * 3000).encode()
    with holding(HeldSecrets(["caf\u00e9-pass"])):
        line = docker._line(None, raw, first=True)
    assert line.text == f"<<untrusted:docker.log.line>>{REDACTED}<</>>"


def test_a_docker_health_output_shows_no_more_than_with_0_4_1_forms() -> None:
    # Docker's cut ends inside the held value: the trim marks it, and the "..." after the mark
    # would be shown where the same output with 0.4.1's forms alone cuts it off.
    text = "Z\\u00FCrich\\u002B\\u0026\\u003C\\u003E@example.com\n"
    value = "y" * (docker.MAX_HEALTH_OUTPUT_BYTES - 6) + text + "..."
    held = HeldSecrets(["Z\u00fcrich+&<>"])
    with holding(held):
        shown = docker._health_message(value)
    with holding(held.as_before):
        before = docker._health_message(value)
    assert not shows_other(common.unfenced(shown), common.unfenced(before))


def test_a_cut_that_finds_a_value_by_its_hidden_character_is_bounded() -> None:
    # No form 0.4.1 did not hold is in the text, but the cut finds the value with the BOM taken
    # out, and its mark keeps the hex run before it from being masked with it.
    text = "7eb2c03440a013b7853aad17374Hunter\ufeff2Hunter2!2001:db8::1Ee"
    with holding(HeldSecrets(["Hunter2Hunter2!"])):
        assert held_bounded(lambda: redact(cut_held(text, 35)), REDACTED) == REDACTED


def test_a_trim_that_finds_a_value_by_its_hidden_character_is_bounded() -> None:
    text = "!\ufeffc*(d)2001:db8::14&&&~ "
    with holding(HeldSecrets(["a$b!c*(d)"])):
        trimmed = held_bounded(lambda: redact(trim_held(text, start=True, least=2)), REDACTED)
    assert trimmed == REDACTED


def test_a_short_held_value_beside_a_removed_secret_is_still_masked() -> None:
    # The secret's marker joins "+" to the token after it; "+" is looked for again between the
    # marks (#212).
    text = "token 7j+eyJVwPwqH1B0AF.fvbqPCtCbfhZfzmYAcA.ch"
    with holding(HeldSecrets(["+", "7j"])):
        assert _errors("network.error", [text], ["7"]) == [
            f"<<untrusted:autobrr.network.error>>token {REDACTED}{REDACTED}{REDACTED}<</>>"
        ]


LONG = "fakevalue1 fakevalue2 fakevalue1x " + "word " * 300


def test_a_long_scrub_kept_within_a_call_is_kept_for_its_own_held_values() -> None:
    with holding(HeldSecrets(["fakevalue1"])):
        first = scrub_held(LONG)
        with holding(HeldSecrets(["fakevalue2"])):
            second = scrub_held(LONG)
    assert "fakevalue2" in first
    assert "fakevalue1" in second
    assert "fakevalue2" not in second


def test_a_long_scrub_kept_within_a_call_is_kept_for_its_own_patterns() -> None:
    with holding(HeldSecrets(["fakevalue1"])):
        plain = scrub_held(LONG)
        overlapping = scrub_held(LONG, also=[re.compile("value1x")])
    assert f"{HELD_MARK}x " in plain
    assert f"{HELD_MARK}x " not in overlapping


def test_a_long_scrub_kept_within_a_call_still_notes_a_user_name() -> None:
    held = HeldSecrets(["fakevalue1"], watch=["fakevalue1"])
    with holding(held):
        scrub_held(LONG, note=False)
        assert held.seen == set()
        scrub_held(LONG)
    assert held.seen == {"fakevalue1"}


def test_views_kept_within_a_call_are_each_long_texts_own() -> None:
    first = "x" * 1100 + " fakevalue1 "
    second = "y" * 1100 + " fake\u200bvalue1"
    assert len(first) == len(second)
    with holding(HeldSecrets(["fakevalue1"])):
        scrub_held(first)
        assert scrub_held(second) == "y" * 1100 + f" {HELD_MARK}"


def test_the_same_long_autobrr_error_twice_is_bounded_both_times() -> None:
    error = "irc Z%c3%bcrich%2b%26%3c%3e:2001:db8::5 R" + ZWSP * 1100
    with holding(HeldSecrets(["Z\u00fcrich+&<>"])):
        errors = _errors("network.error", [error, error], ["R"])
    assert errors == [f"<<untrusted:autobrr.network.error>>{REDACTED}<</>>"] * 2


def test_a_tdarr_kept_name_is_bounded_as_its_text_shows_it() -> None:
    # The name is longer than a file's text: the cut after a short marker for a long form would
    # reach a word 0.4.1's cut did not.
    form = quote(quote("&" * 20, safe=""), safe="")
    name = form + "".join(f" a{i % 10}@b.io" for i in range(14)) + " NEIGHBOR.mkv"
    held = HeldSecrets(["&" * 20])
    with holding(held):
        shown = common.text("tdarr", "file", tdarr._stored_name("/m/" + name))
    with holding(held.as_before):
        before = common.text("tdarr", "file", tdarr._stored_name("/m/" + name))
    assert before is not None
    assert "NEIGHBOR" not in before
    assert not shows_other(common.unfenced(shown), common.unfenced(before))


def test_a_name_another_call_notes_meanwhile_is_kept_when_a_bound_masks() -> None:
    held = HeldSecrets(["Fake&Key<1>", "alice-fake"], watch=["alice-fake"])

    def make(using: HeldSecrets) -> str:
        found = redact(using.scrub("Fake%2526Key%253C1%253E@example.com"))
        # Another call, in its own context, notes a name while this bound runs.
        contextvars.Context().run(held.note, "by alice-fake")
        return found

    assert bounded(held, make, REDACTED) == REDACTED
    assert held.seen == {"alice-fake"}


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


@pytest.mark.parametrize("read", [redact, scrub_held])
def test_a_user_name_in_a_bounded_output_that_is_shown_is_noted(
    read: Callable[[str], str],
) -> None:
    # The text holds a form 0.4.1 did not hold, so it is bounded; it shows no more, so it is
    # given, and the user name in it is noted (#300).
    held = HeldSecrets(["Fake&Key<1>", "alice-fake"], watch=["alice-fake"])
    with holding(held):
        shown = read("user alice-fake key Fake\\u0026Key\\u003C1\\u003E")
    assert shown.split()[:3:2] == ["user", "key"]
    assert held.seen == {"alice-fake"}


def test_a_tdarr_job_fallback_line_is_charged_when_no_line_0_4_1_gave_fits() -> None:
    masked = f"<<untrusted:tdarr.report.line>>{REDACTED}<</>>"
    cost = len(json.dumps(masked)) + 2
    report = _report(f"error: transcode of '{KNWP_PATH}' failed\n")
    name = tdarr.ReportName(name="r", kind="transcode", job_id="j1", started=None)
    budget = [cost + 1]
    with holding(HeldSecrets(["&knwP"])):
        job = tdarr._bounded_job_report(name, report, 5, budget)
    assert job.lines == [masked]
    assert budget == [1]


def test_a_name_another_held_set_notes_in_a_bound_is_its_own() -> None:
    # A bound gathers only the names its own held values note; another set's stay with it.
    held = HeldSecrets(["Fake&Key<1>", "alice-fake"], watch=["alice-fake"])
    other = HeldSecrets(["bob-fake"], watch=["bob-fake"])

    def make(_: HeldSecrets) -> str:
        other.scrub("by bob-fake")
        return "plain"

    with holding(held):
        assert bounded(held, make, REDACTED) == "plain"
    assert held.seen == set()
    assert other.seen == {"bob-fake"}


def test_a_cut_that_falls_back_notes_no_name_its_comparison_found() -> None:
    held = HeldSecrets(["~tilde_.-", "&knwP", "watchedusr7"], watch=["watchedusr7"])
    text = "watchedusr7 password=4c%&knwP.eyJixm\n2001:db8::1%eth0\\u002\u180e6knwP&"
    with holding(held):
        assert cut_held(text, 54) == HELD_MARK
    assert held.seen == set()
