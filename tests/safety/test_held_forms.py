"""More forms of a held value, and a held-value search bounded on many values (#134).

Each expected form is written out by hand from the encoder's documentation or source (cited in
``redact._forms``), not computed by the code under test.
"""

from __future__ import annotations

import json
import re
import time
import unicodedata
from collections.abc import Callable
from urllib.parse import quote, quote_plus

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
from mcparr.safety.fence import MARKUP_ESCAPES, clean_text, strip_invisible
from mcparr.safety.redact import (
    HELD_MARK,
    REDACTED,
    HeldSecrets,
    cut_held,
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


def test_an_autobrr_error_with_a_run_of_overlaps_is_read_in_linear_time() -> None:
    # Each "abab" overlaps the one before it, back to the held value: checked against all taken
    # so far, 4 KB took about 30 s.
    text = "fakeheldab\u200b" + "ab" * (1 << 15)
    with holding(HeldSecrets(["fakeheldab"])):
        errors = within(3, lambda: _errors("network.error", [text], ["abab"]))
    assert errors == [f"<<untrusted:autobrr.network.error>>{REDACTED}<</>>"]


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
