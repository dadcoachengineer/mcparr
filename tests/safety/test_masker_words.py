"""The masker's fallback by words (#333, step 3, PR 2).

Where the redactor's newest shape passes would show something an older pass set hid (a session
cookie's key, a bearer value glued to an address), ``redact()`` gives the older output, which can
show what a later fix masks. The masker used to mask the whole text there. Now it masks each word
(a run of characters between white space) the outputs disagree on, keeps the rest, and masks the
whole text only where what it wrote would still show something that any output hides.

1. Exact rows for each shape that falls back today.
2. A property: where the text falls back, the output shows nothing that ``redact_as_before``, the
   shape passes or ``redact`` hide (elsewhere, nothing that ``redact`` hides), and no declared or
   held value in any encoding #333 pins. A character counts as hidden by an output only if every
   way the output can be laid over the text hides it; the oracle is the one of
   ``test_masker_redactor`` and does not use the masker. ``SEEDS`` texts run in the suite;
   ``MCPARR_WORD_SEEDS`` runs more.
3. Order and hash seed do not change the output.
"""

from __future__ import annotations

import json
import os
import random
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

from mcparr.safety import masker
from mcparr.safety.fence import one_line, strip_invisible
from mcparr.safety.masker import Category, Declared, Literal, _laid, marked, mask
from mcparr.safety.redact import (
    HELD_MARK,
    TRUNCATED,
    HeldSecrets,
    current_held,
    holding,
    redact,
    redact_as_before,
    redact_strict,
    redact_strict_outputs,
    unstepped,
)
from safety.test_masker import encoded
from safety.test_masker_redactor import (
    _MARKS,
    _piece,
    _token,
    _values,
    lay_over,
)

C = Category.CREDENTIAL
SEEDS = 600
COOKIE, IPV6, BANG = "sid_1=abc123", "Bearer abcdef123!2001:db8::1", "Bearer abc123!def&"
SHAPES = {"cookie": COOKIE, "ipv6": IPV6, "bang": BANG}

# Where each shape stands: the text, and what the masker gives. A shape that falls back is
# hidden as the word it is in.
_AT = {
    "alone": "{s}",
    "twice": "{s} {s}",
    "start": "{s} failed to connect",
    "end": "failed to connect {s}",
    "sentence": "Request to the indexer failed ({s}), retrying in 30 s",
}
_WORDS = {
    ("cookie", "alone"): "[REDACTED]",
    ("cookie", "twice"): "[REDACTED] [REDACTED]",
    ("cookie", "start"): "[REDACTED] failed to connect",
    ("cookie", "end"): "failed to connect [REDACTED]",
    ("cookie", "sentence"): "Request to the indexer failed [REDACTED] retrying in 30 s",
    ("ipv6", "alone"): "Bearer [REDACTED]",
    ("ipv6", "twice"): "Bearer [REDACTED] Bearer [REDACTED]",
    ("ipv6", "start"): "Bearer [REDACTED] failed to connect",
    ("ipv6", "end"): "failed to connect Bearer [REDACTED]",
    ("ipv6", "sentence"): "Request to the indexer failed (Bearer [REDACTED] retrying in 30 s",
    ("bang", "alone"): "Bearer [REDACTED]",
    ("bang", "twice"): "Bearer [REDACTED] Bearer [REDACTED]",
    ("bang", "start"): "Bearer [REDACTED] failed to connect",
    ("bang", "end"): "failed to connect Bearer [REDACTED]",
    ("bang", "sentence"): "Request to the indexer failed (Bearer [REDACTED] retrying in 30 s",
}


@pytest.mark.parametrize(("shape", "where"), list(_WORDS))
def test_a_shape_that_falls_back_loses_its_word_and_nothing_else(shape: str, where: str) -> None:
    value = _AT[where].format(s=SHAPES[shape])
    assert redact_strict(value) is None
    assert mask(value, Declared()) == _WORDS[shape, where]


# A shape glued to other text, a declared value beside it, and a held one.
_GLUED = [
    ("xsid_1=abc123y", "[REDACTED]"),
    ("sid_1=abc123fake-pass-0000 ok", "[REDACTED] ok"),
    ("login fake-pass-0000 sid_1=abc123 ok", "login [REDACTED] [REDACTED] ok"),
    ("Bearer abcdef123!2001:db8::1fake-pass-0000 ok", "Bearer [REDACTED] ok"),
    (
        "login fake-pass-0000 Bearer abcdef123!2001:db8::1 ok",
        "login [REDACTED] Bearer [REDACTED] ok",
    ),
    ("Bearer abc123!def&fake-pass-0000 ok", "Bearer [REDACTED] ok"),
    ("login fake-pass-0000 Bearer abc123!def& ok", "login [REDACTED] Bearer [REDACTED] ok"),
    # A shape another pass hides, in the same text as one that falls back.
    ("sid_1=abc123 password=hunter2x", "[REDACTED] password=[REDACTED]"),
    ("Bearer abc123!def&password=hunter2x ok", "Bearer [REDACTED] ok"),
    # The shape twice, one of them in a form the older passes show whole.
    (
        "Bearer abcdef123!2001:db8::1 A.I. Example=Bearer abcdef123!2001:db8::1: Plex Error",
        "Bearer [REDACTED] A.I. Example=Bearer [REDACTED] Plex Error",
    ),
]


@pytest.mark.parametrize(("value", "expected"), _GLUED)
def test_a_shape_glued_to_text_and_beside_a_declared_value(value: str, expected: str) -> None:
    assert mask(value, Declared((Literal("fake-pass-0000", C),))) == expected
    # A held value is the same as a declared one.
    with holding(HeldSecrets(["fake-pass-0000"])):
        assert mask(value, Declared()) == expected


def test_the_one_text_in_522_that_a_per_word_comparison_left_showing() -> None:
    """The prototype compared each word of the newest output with the whole older one, so a
    piece of an address that the older output showed in a second place let it stay."""
    value = (
        "123e4567-e89b-12d3-a456-426614174000) Anime.Name.-.01.(BD.1080p.FLAC).[GroupName].mkv "
        "Bearer abcdef123!2001:db8::1\nA.I. Artificial Example=Bearer abcdef123!2001:db8::1: "
        "Plex Error: Plex Library 'Movies' not found: Movies, TV Shows, Anime, "
    )
    masked = mask(value, Declared())
    assert masked is not None
    assert "db8" not in masked
    assert masked.startswith("123e4567-e89b-12d3-a456-426614174000) Anime.Name.-.01.(BD.1080p")
    assert masked.endswith("Plex Error: Plex Library 'Movies' not found: Movies, TV Shows, Anime, ")


# Texts where the redactor's output, laid over the text, is hidden where the shape passes' is
# not, or the other way: the outputs are compared in every way they can be laid over the text.
_LAID = [
    # The first word is a cookie, in the newest passes only; the redactor's older output hides
    # the tail, and a lone space between two markers could be any space of the text.
    (
        "QBT_SID_8080=fakeSessIdValue01:Authorization: Bearer abcDEF1234567890token=Bearer abc123"
        "[2001:db8::15]:7878(",
        [],
        "[REDACTED] [REDACTED]",
    ),
    (
        "token=Bearer abc123,O8YmVvPd9pBrHuVp; 2001:db8:1::e85 - "
        "o8YmvVPD9PbRhuvP=qbt_sid_1=abc123;",
        ["o8YmvVPD9PbRhuvP"],
        "token=[REDACTED],[REDACTED]; [REDACTED-IP] - [REDACTED]=[REDACTED];",
    ),
    # The same with an "&": the last step takes the marker for the next piece in (#364).
    (
        "token=Bearer abc123&O8YmVvPd9pBrHuVp; 2001:db8:1::e85 - "
        "o8YmvVPD9PbRhuvP=qbt_sid_1=abc123;",
        ["o8YmvVPD9PbRhuvP"],
        "token=[REDACTED]; [REDACTED-IP] - [REDACTED]=[REDACTED];",
    ),
    # Two runs with one space between them, which could be laid on any space of the text: the
    # text written would show what an output hides, so it is masked whole.
    ("Bearer abcdef123!2001:db8::1,Authorization: Bearer abcDEF1234567890 -", [], None),
    # A word is masked whole, from its first character to its last, where an output ends or
    # starts a run inside it; a word beside it is not.
    ("sid_1=abc123(token=Bearer abc123&", [], "[REDACTED]"),
    ("sid_1=abc123 =Y ", [], "[REDACTED] [REDACTED] "),
    (
        "qbt_sid_1=abc123 = a, Bearer abcdef123!2001:db8::1 ",
        [],
        "[REDACTED] = [REDACTED] Bearer [REDACTED] ",
    ),
    # A word ends at any white space, not only at a space.
    ("sid_1=abc123\u00a0failed to connect", [], "[REDACTED]\u00a0failed to connect"),
    ("sid_1=abc123\u2003failed", [], "[REDACTED]\u2003failed"),
]


@pytest.mark.parametrize(("value", "values", "expected"), _LAID)
def test_outputs_are_compared_in_every_way_they_are_laid_over_the_text(
    value: str, values: list[str], expected: str | None
) -> None:
    assert mask(value, Declared(tuple(Literal(v, C) for v in values))) == expected


def test_a_text_with_a_held_value_the_passes_do_not_fall_back_on_is_masked_as_on_main() -> None:
    # It does not fall back, so the output is redact()'s alone, as on main.
    value = 'Bearer b.c!Bearer\tab-"sid_8:-'
    with holding(HeldSecrets(["ab"])):
        assert mask(value, Declared()) == 'Bearer [REDACTED] [REDACTED]-"sid_8:[REDACTED]'


# Texts that fall back with a value held, as realistic as the shapes allow. The output of each is
# worked out from what the outputs hide. ``redact()`` and ``redact_as_before()`` run on the text
# by itself, with the held values; the passes alone (``redact_strict_outputs``) run on it with no
# value held, so they do not know the held host or user name and read an address as an email. The
# masker hides what any of them hides, and what its own pass hides on the text marked.
_HELD_FALLS = [
    # redact() and redact_as_before(): ``sid_8:ytoken=[REDACTED] [REDACTED-IP]:[REDACTED]-`` (the
    # bearer value, the address, and ``ab``; on main the address showed, #359). The passes alone:
    # ``sid_8:ytoken=[REDACTED] [REDACTED-IP]-`` and ``sid_8:[REDACTED] [REDACTED-IP]-``. They
    # disagree on the word after the bearer value, so the masker masks that word: the ``-`` at its
    # end is an edge of a word and stays, as on main (where the address showed).
    (
        "sid_8:ytoken=xBearer 2001:db8::1:ab-",
        ["ab", "jsmith", "nas.example.net"],
        [],
        "[REDACTED] [REDACTED]-",
    ),
    # redact() and redact_as_before() know the held host: ``ssh jsmith@[REDACTED] backup
    # sid_1=abc123``, which shows the cookie. The passes alone read ``jsmith@nas.example.net`` as
    # an email: ``ssh [REDACTED-EMAIL] backup [REDACTED]`` (the second outcome). Together: the
    # email whole, and the cookie.
    (
        "ssh jsmith@nas.example.net backup sid_1=abc123",
        ["nas.example.net"],
        [],
        "ssh [REDACTED-EMAIL] backup [REDACTED]",
    ),
    # As above, with the user name and a password held: redact() hides ``jsmith`` and the host as
    # two runs, the passes alone the email as one. The masker hides the email whole.
    (
        "ssh jsmith@nas.example.net backup sid_1=abc123",
        ["jsmith", "nas.example.net", "Pa55w0rdFake"],
        ["jsmith"],
        "ssh [REDACTED-EMAIL] backup [REDACTED]",
    ),
    # redact() and redact_as_before(): ``ssh jsmith@[REDACTED] backup Bearer [REDACTED]!
    # [REDACTED-IP]`` (the host, the bearer value, the address after the bang). The passes alone:
    # the email whole, and the same bearer run (the second outcome ends it at the bang). The
    # email is hidden whole, and the bearer value with the bang and the address.
    (
        "ssh jsmith@nas.example.net backup Bearer abcdef123!2001:db8::1",
        ["nas.example.net"],
        [],
        "ssh [REDACTED-EMAIL] backup Bearer [REDACTED]",
    ),
    (
        "ssh jsmith@nas.example.net backup Bearer abcdef123!2001:db8::1",
        ["jsmith", "nas.example.net", "Pa55w0rdFake"],
        ["jsmith"],
        "ssh [REDACTED-EMAIL] backup Bearer [REDACTED]",
    ),
    # redact() shows ``abc123!def&``: only the host is hidden. The passes alone hide the email
    # whole, and in their second outcome ``abc123!def`` as a bearer value. So both are hidden.
    (
        "ssh jsmith@nas.example.net backup Bearer abc123!def&",
        ["nas.example.net"],
        [],
        "ssh [REDACTED-EMAIL] backup Bearer [REDACTED]",
    ),
    # A held password glued to a header name. redact() hides the password and the value after
    # the colon, and the value runs to the end of the text, but it shows the header's name
    # (``X-Plex-Token``); redact_as_before() hides the later password too. The passes alone do
    # not know the password: they hide the name and the value but show the later password. The
    # masker hides the password, the header's name and everything after the colon.
    (
        "reply Pa55w0rdFakeX-Plex-Token\u2003: Bearer abc12345 then sid_1=abc123 Pa55w0rdFake",
        ["Pa55w0rdFake"],
        [],
        "reply [REDACTED]\u2003: [REDACTED]",
    ),
    (
        "reply Pa55w0rdFakeSet-Cookie\t:\xa0x1y2z3 then Bearer abcdef123!2001:db8::1 Pa55w0rdFake",
        ["Pa55w0rdFake"],
        [],
        "reply [REDACTED] :\xa0[REDACTED]",
    ),
    (
        "reply Pa55w0rdFakeX-Api-Key :\xa0 k9k9k9 then Bearer abc123!def& Pa55w0rdFake",
        ["Pa55w0rdFake"],
        [],
        "reply [REDACTED] :\xa0 [REDACTED]",
    ),
]


@pytest.mark.parametrize(("value", "held", "users", "expected"), _HELD_FALLS)
def test_a_text_that_falls_back_with_a_value_held_hides_what_every_output_hides(
    value: str, held: list[str], users: list[str], expected: str
) -> None:
    with holding(HeldSecrets(held, user_names=users)):
        assert mask(value, Declared()) == expected


# Crafted texts, found by searching, where one outcome among the outputs is what hides a run: with
# the redactor's output, its older output (f2c9936's) or the passes' own dropped from the outputs
# laid over the text, each of these is masked differently. ``why`` says which.
_CRAFTED = json.loads(
    (Path(__file__).parent / "data" / "masker_fallback_held.json").read_text(encoding="utf-8")
)


@pytest.mark.parametrize("row", _CRAFTED, ids=[str(i) for i in range(len(_CRAFTED))])
def test_a_crafted_text_that_falls_back_with_a_value_held_is_masked_by_every_output(
    row: dict[str, Any],
) -> None:
    declared = Declared(tuple(Literal(v, C) for v in row["declared"]))
    with holding(HeldSecrets(row["held"])):
        assert mask(row["text"], declared) == row["expected"], row["why"]


def test_the_third_output_of_the_passes_is_compared_with_the_first() -> None:
    value = "203.0.113.72=in)&#73;&#54;&#67;&#78;&#48;&Bearer abcdef123!2001:db8::1/M vu9y"
    assert mask(value, Declared((Literal("I6CN0", C),))) == "[REDACTED] [REDACTED] vu9y"


def test_a_text_the_redactor_cut_is_cut_where_it_cut_it_after_a_fallback() -> None:
    masked = mask("sid_1=abc123 " + "abcdef " * 12000, Declared())
    assert masked is not None
    assert masked.startswith("[REDACTED] abcdef abcdef")
    assert masked.endswith(TRUNCATED)
    assert 65_000 < len(masked) < 66_000


# A pass writes white space beside a marker that the text does not have: ``Cookie:x`` is written
# ``Cookie: [REDACTED]``. Such an output is laid over the text with that white space taken out,
# and the text is masked in part, as the redactor masks it.
_HEADERS = [
    (
        "plex server error: Cookie:SID=abc123 rejected",
        "[REDACTED] server error: Cookie: [REDACTED]",
    ),
    (
        "Request to plex failed: Authorization:Bearer abc123def456",
        "Request to [REDACTED] failed: Authorization: [REDACTED]",
    ),
    ("plex X-Api-Key:abc123 y", "[REDACTED] X-Api-Key: [REDACTED]"),
    ("plex Set-Cookie:a=b; Path=/ z", "[REDACTED] Set-Cookie: [REDACTED]"),
    (
        "plex Proxy-Authorization:Basic dXNlcjpwYXNz ok",
        "[REDACTED] Proxy-Authorization: [REDACTED]",
    ),
    ("plex x-plex-token:abc ok", "[REDACTED] x-[REDACTED]-token:[REDACTED] ok"),
    ("plex Cookie : a=b ok", "[REDACTED] Cookie : [REDACTED]"),
]


@pytest.mark.parametrize(("value", "expected"), _HEADERS)
def test_a_header_written_with_a_space_the_text_does_not_have_is_masked_in_part(
    value: str, expected: str
) -> None:
    held = HeldSecrets(["plex"], watch=["plex"])
    with holding(held):
        assert mask(value, Declared()) == expected
    assert held.seen == {"plex"}


# With ``Secret99Q`` held. The first two do not fall back, so the output is the one on main: the
# redactor's, which hides the value and what follows the second colon. The third falls back, and
# the masker hides at least all of what the redactor and the shape passes hide.
_LEAKS = [
    ("Secret99QCookie:Cookie: ", "[REDACTED]Cookie: [REDACTED]"),
    ("Secret99Q\xa0Cookie:Cookie: ", "[REDACTED]\xa0Cookie: [REDACTED]"),
    # A header with an empty value, after a mark: the marker the pass writes has a space the
    # text has not, and the run it hides ends at the colon.
    ("sid_1=Cookie: ", "[REDACTED] "),
]


@pytest.mark.parametrize(("value", "expected"), _LEAKS)
def test_nothing_a_header_hides_is_shown_where_the_text_ends_in_its_white_space(
    value: str, expected: str
) -> None:
    with holding(HeldSecrets(["Secret99Q"])):
        masked = mask(value, Declared())
    assert masked == expected
    assert "Secret99Q" not in str(masked)


# Headers with white space of each kind before and after the colon, with a value glued in front
# (declared, or held), and with an empty value. Where the text falls back, what a header's pass
# hides is hidden by the masker, and white space beside a marker stays as the text has it, whether
# it is a space, a tab, a no-break space, U+2003 or U+3000; a run the white space leaves empty is
# not written. Where the text does not fall back it is the same: the space a pass writes after a
# header's colon is let go in laying its output over the text, so the text is no longer masked
# whole, as it was on main (#333, step 3, PR 3).
_WHITE_SPACE = [
    ("w1Xa1Cookie :Cookie:  ", ["w1Xa1"], [], "[REDACTED]Cookie :[REDACTED] [REDACTED]"),
    (
        "DaB5t6nfcookie :\u2003Cookie:  ",
        ["9MvyF"],
        ["DaB5t6nf", "d9f4pnv3"],
        "[REDACTED]cookie : [REDACTED]",
    ),
    (
        "gvQ9pX-EMBY-TOKEN\u00a0:\u00a0Cookie: \u3000",
        ["gvQ9p"],
        [],
        "[REDACTED]X-EMBY-TOKEN\u00a0:\u00a0[REDACTED] [REDACTED]",
    ),
    (
        "d,B4RTRwhVarxqX-Api-Key:\u2003",
        ["f99eab0ba1a85ea476466e675793646d"],
        ["B4RTRwhVarxq"],
        "d,[REDACTED]X-Api-Key: [REDACTED]",
    ),
    (
        "ijWs2BMwX-Auth-Token\u2003:xjXoOBE - Movies\u00a0Bearer abc123!def&/",
        ["o0ACa", "ijWs2BMw", "Qcsmf"],
        [],
        "[REDACTED]\u2003:[REDACTED]",
    ),
    (
        "sid_1=abc123 Secret99Qx-api-key :\u3000xcKnw1v ",
        ["Secret99Q"],
        ["mRQaKBNo"],
        "[REDACTED]x-api-key :\u3000[REDACTED] ",
    ),
    (
        "jlb Secret99QSET-COOKIE\u00a0:a=b; c=dsid_1=abc123\u3000",
        ["fx3ALV82EIVK", "Secret99Q"],
        [],
        "jlb [REDACTED]SET-COOKIE\u00a0[REDACTED]\u3000",
    ),
    (
        "m0of8dH3X-PLEX-TOKEN\u2003:\u3000/",
        ["84409e967abc31ed2348839da930000b"],
        ["m0of8dH3"],
        "[REDACTED]X-PLEX-TOKEN\u2003: [REDACTED]",
    ),
    (
        "cC7o7x-api-key :\u00a0Cookie: \u3000",
        ["LHxVE"],
        ["cC7o7", "eY0h6JWcwToM", "Secret99Q"],
        "[REDACTED]x-api-key :\u00a0[REDACTED] [REDACTED]",
    ),
    (
        " &#x4a;&#x33;&#x41;&#x72;&#x5a;&#x6a;&#x4d;&#x6f; "
        "&J%E2%80%8B3%E2%80%8BA%E2%80%8BR%E2%80%8BZ%E2%80%8BJ%E2%80%8BM%E2%80%8BO"
        "j3arZJmOset-cookie\u00a0:\u3000&j3arZJmOset-cookie\u00a0:\u3000 ",
        ["j3arZJmO"],
        [],
        " [REDACTED]\u3000 ",
    ),
    (
        "8547ZXrvArPnX-Api-Key\u00a0: ",
        ["ZXrvArPn"],
        ["26742fca86421cffb821359f0cc8a76d"],
        "[REDACTED]\u00a0: ",
    ),
]


@pytest.mark.parametrize(("value", "declared", "held", "expected"), _WHITE_SPACE)
def test_white_space_beside_a_marker_stays_as_the_text_has_it(
    value: str, declared: list[str], held: list[str], expected: str | None
) -> None:
    with holding(HeldSecrets(held)):
        assert mask(value, Declared(tuple(Literal(v, C) for v in declared))) == expected


def test_only_white_space_beside_a_marker_is_let_go_in_laying_an_output() -> None:
    assert _laid("Cookie:x", "Cookie: [REDACTED]") == [(7, 8, ("[REDACTED]",))]
    assert _laid("ab c", "ab  [REDACTED]") == [(3, 4, ("[REDACTED]",))]
    # A piece that is not in the text, white space away from a marker, and a text of its own.
    assert _laid("Cookie:x", "Cookie; [REDACTED]") is None
    assert _laid("abc", "a b [REDACTED]") is None
    assert _laid("xCookie:x", "Cookie: [REDACTED]") is None
    assert _laid("Cookie:x", "Cookie:x") == []
    assert _laid("Cookie:x", "Cookie: x") is None


def test_a_held_value_in_a_text_the_passes_do_not_fall_back_on_is_hidden_as_on_main() -> None:
    value = "token=Bea\u200brer abc123 FAKE-BSGAZJ ="
    with holding(HeldSecrets(["fake-BsGaZJ"])):
        assert mask(value, Declared()) == "token=[REDACTED] [REDACTED] ="


# The words of realistic errors and log lines that a shape does not touch stay.
_LINES = [
    "Request to http://indexer.example.net/api failed: {s} (HTTP 401) after 3 retries",
    "[2026-12-21 17:30:02] WARN  qbittorrent: login rejected, sent {s} to host qb.example.net",
    "Error: unable to reach the download client at dl.example.net: {s}; falling back to the queue",
    "Sonarr health check: indexer Example Tracker is unavailable ({s}) for 4 hours",
    "Radarr could not import Movie.Name.2021.1080p.BluRay.x264-GRP: reply held {s} in the body",
    "autobrr filter 'TV 1080p' rejected release Show.Name.S02E05.720p.WEB-GRP, said {s}",
    "Tdarr node Node-2 stopped transcoding /media/tv/Show Name/Season 02/Show.mkv: {s}",
    "{s} was in the response for request GET /api/v2/torrents/info from client.example.net",
    "Uptime check Home Router (router.example.net) is DOWN, body began with {s} then ended",
]


@pytest.mark.parametrize("shape", [COOKIE, IPV6, BANG])
@pytest.mark.parametrize("line", _LINES)
def test_the_words_a_shape_does_not_touch_stay_in_a_realistic_line(line: str, shape: str) -> None:
    masked = mask(line.format(s=shape), Declared())
    assert masked is not None
    kept = Counter(masked.split())
    wanted = Counter(word for word in line.split() if "{s}" not in word)
    assert not wanted - kept
    assert not any(part in masked for part in ("abc123", "db8", "abcdef123"))


def test_the_text_is_masked_whole_where_what_is_written_would_show_what_an_output_hides(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A marker of the text's own cannot be told from a hidden run, so it is masked whole.
    assert mask("[REDACTED] sid_1=abc123", Declared()) is None
    # An output that cannot be laid over the text is no output to compare.
    monkeypatch.setattr(masker, "redact_strict_outputs", lambda _: (("a", "b"), True))
    assert mask("sid_1=abc123", Declared()) is None


def test_a_watched_held_value_in_a_text_that_falls_back_is_noted() -> None:
    held = HeldSecrets(["dashboard"], watch=["dashboard"])
    with holding(held):
        assert mask("dashboard x sid_1=abc123 y", Declared()) == "[REDACTED] x [REDACTED] y"
    assert held.seen == {"dashboard"}


# --- the property -------------------------------------------------------------------------------

_SHAPE_LIST = [
    COOKIE,
    "qbt_sid_1=abc123",
    "Cookie: a=b; sid_2=zz",
    "QBT_SID_8080=fakeSessIdValue01",
    IPV6,
    BANG,
    "Bearer x!y&z",
    "Bearer x!2001:db8::1",
    "Bearer abc123!def=2001:db8::1",
    "Bearer abcDEF123xyz",
    "token=Bearer abc123",
    "Authorization: Bearer abcDEF1234567890",
    "[2001:db8::15]:7878",
    "ops@mail.example.org",
    "https://u:pw@t.example.org/announce?passkey=0123456789abcdef",
    "Cookie:SID=abc123",
    "Authorization:Bearer abc123def456",
    "X-Api-Key:abc123",
    "Set-Cookie:a=b; Path=/",
    "Proxy-Authorization:Basic dXNlcjpwYXNz",
    "Cookie : a=b",
    "x-plex-token:\tabc",
]
_REMOVED = ["\u200b", "\u00ad", "\U0001d173"]
_PLAIN = ["failed", "to", "connect", "(retrying)", "in", "30", "s", "Movies", "-", "x264", "1080p"]
_JOIN = [
    " ", " ", " ", "&", "=", ",", "/", "", ":", ")", "(", " - ", "; ",
    "\t", "\xa0", "\u2003", "\u3000", "", "",
]  # fmt: skip
# Every header the redactor's header passes read, written with white space of each kind before
# and after the colon, with a value or an empty one, glued to what is before it or not.
_HEADER_NAMES = [
    "Authorization", "Proxy-Authorization", "Cookie", "Set-Cookie", "X-Api-Key", "X-Plex-Token",
    "X-Auth-Token", "X-Emby-Authorization", "X-Emby-Token", "X-MediaBrowser-Token",
]  # fmt: skip
_SPACES = ["", " ", "\t", "\xa0", "\u2003", "\u3000"]


def _header(rng: random.Random, values: list[str]) -> str:
    name = rng.choice(_HEADER_NAMES)
    name = rng.choice([name, name.lower(), name.upper()])
    value = rng.choice(
        [
            "",
            "",
            f"x{_token(rng, 6)}",
            f"Bearer {_token(rng, 8)}",
            "a=b; c=d",
            "Cookie:",
            "Cookie: ",
        ]
    )
    header = f"{name}{rng.choice(_SPACES)}:{rng.choice(_SPACES)}{value}"
    # A value glued in front, and the header twice, with something between or nothing.
    if rng.random() < 0.4:
        header = rng.choice(values) + header
    if rng.random() < 0.4:
        header += rng.choice(["", " ", "\t", ";", "&"]) + header
    return header


def _words_text(rng: random.Random, values: list[str]) -> tuple[str, list[tuple[int, int]]]:
    """A text of shapes, other pieces and values in their encoded forms, and where each value
    stands in the text as a fence shows it."""
    parts: list[str] = []
    stands: list[tuple[int, int]] = []
    for _ in range(rng.randrange(1, 7)):
        roll = rng.random()
        if roll < 0.2:
            part = _header(rng, values)
        elif roll < 0.4:
            part = rng.choice(_SHAPE_LIST)
        elif roll < 0.55:
            part = _piece(rng)
        elif roll < 0.7:
            part = rng.choice(_PLAIN)
        elif roll < 0.8:
            part = _token(rng, rng.randrange(1, 10))
        else:
            form = rng.choice(encoded(rng.choice(values)))
            if rng.random() < 0.7:
                # Between spaces, an output can be laid over the value in one way only, so
                # the oracle can tell what it hides; glued to other text it cannot, and the
                # form is only compared with the outputs.
                parts.append(" ")
                start = len(strip_invisible("".join(parts)))
                stands.append((start, start + len(strip_invisible(form))))
                form = form + " "
            part = form
        parts.append(part)
        parts.append(rng.choice(_JOIN))
    text = "".join(parts)
    if rng.random() < 0.1:
        # A character a fence removes leaves the places of the values as they are.
        at = rng.randrange(len(text) + 1)
        text = text[:at] + rng.choice(_REMOVED) + text[at:]
    return text, stands


_BESIDE = re.compile(rf"\s*({_MARKS.pattern})\s*")


def lay(text: str, output: str) -> tuple[list[bool], bool]:
    """For each character of ``text``, whether some way of laying ``output`` over it shows it,
    and whether the output could be laid as it is. A pass writes white space beside a marker that
    the text does not have (``Cookie: [REDACTED]`` for ``Cookie:x``): where the output cannot be
    laid as it is, it is laid with that white space taken out, and white space of the text counts
    as shown (which no output is then held to hide)."""
    try:
        return lay_over(text, output)[0], True
    except AssertionError:
        shows = lay_over(text, _BESIDE.sub(r"\1", output))[0]
        return [shown or char.isspace() for shown, char in zip(shows, text, strict=True)], False


class Result:
    """What one seed gave: where the output shows what an output hides, and what it was."""

    def __init__(self) -> None:
        self.found: list[str] = []
        self.counts: Counter[str] = Counter()


def _case(seed: int) -> tuple[str, list[tuple[int, int]], list[str], list[str]]:
    """The text of a seed, where its values stand, the values held and the values declared."""
    rng = random.Random(seed)  # noqa: S311 - a repeatable test table, not a secret
    values = _values(rng)
    if rng.random() < 0.3:
        values.append("Secret99Q")
    text, stands = _words_text(rng, values)
    held = [v for v in values if rng.random() < 0.4]
    if rng.random() < 0.5:
        # A text that falls back with a value held: a shape the newest passes mask and the older
        # output shows, and a held value (between spaces, so the oracle can lay it) either side.
        held.append(rng.choice(values))
        front = f"{rng.choice(held)} "
        glued = rng.choice(held) + _header(rng, held)
        text = f"{front}{text} {rng.choice([COOKIE, IPV6, BANG])} {glued} {rng.choice(held)}"
        shift = len(strip_invisible(front))
        stands = [(start + shift, end + shift) for start, end in stands]
    return text, stands, held, [v for v in values if v not in held]


def check(seed: int, result: Result) -> None:
    text, stands, held, literals = _case(seed)
    declared = Declared(tuple(Literal(v, C) for v in literals))
    line = one_line(text)
    with holding(HeldSecrets(held)):
        masked = mask(line, declared)
        # The masker's answer has the last step over it, and is compared with main's: the
        # redactor's without it (#379).
        with unstepped():
            main = redact(line)
            plain = mask(line, declared)
        outputs = {"as_before": redact_as_before(line), "redact": main}
        shapes = redact_strict_outputs(line)[0]
        spans = declared.masker(frozenset(), current_held()).spans(line)
        fell = redact_strict_outputs(marked(line, spans, HELD_MARK))[1]
    result.counts["texts"] += 1
    result.counts["fell back"] += fell
    if masked is None:
        result.counts["whole"] += 1
        result.counts["whole after a fallback"] += fell
        return
    here = strip_invisible(line)
    shown, exact = lay(here, masked)
    # A text that does not fall back is compared with ``redact()`` alone, as on main.
    compared = [*outputs.items(), *((f"shape {i}", o) for i, o in enumerate(shapes))]
    for label, output in compared if fell else [("redact", outputs["redact"])]:
        by_it, _ = lay(here, output)
        for at in range(len(here)):
            # Where the step changed the answer, white space beside a marker cannot be placed.
            placed = exact and plain == masked
            if not by_it[at] and shown[at] and (placed or not here[at].isspace()):
                result.found.append(f"{seed} {label} shows {here[at]!r} at {at}")
    # With white space beside a marker left out, a piece of the output can stand inside a value
    # that is in fact hidden, so the values are checked only where the output is laid as it is
    # (and where each piece of it stands in the text once, or it could be laid in another way).
    pieces = [piece for piece in _MARKS.split(masked) if piece]
    exact = exact and all(here.count(piece) == 1 for piece in pieces)
    result.counts["values checked"] += exact
    for start, end in stands if exact else []:
        for at in range(start, min(end, len(here))):
            if shown[at]:
                result.found.append(f"{seed} value shows {here[at]!r} at {at}")


def run(seeds: range) -> Result:
    result = Result()
    for seed in seeds:
        try:
            check(seed, result)
        except AssertionError as error:
            result.found.append(f"{seed} {error}")
    return result


def test_the_output_shows_nothing_the_outputs_or_the_values_hide() -> None:
    count = int(os.environ.get("MCPARR_WORD_SEEDS", SEEDS))
    result = run(range(count))
    assert result.found == []
    # The run is of texts that fall back, not only of texts that do not.
    assert result.counts["fell back"] > count // 20


# --- order and hash seed ------------------------------------------------------------------------

_TABLE = [
    "login fake-pass-0000 sid_1=abc123 Bearer abcdef123!2001:db8::1 ok",
    "fake-pass-0001Bearer abc123!def&fake-pass-0000 sid_1=abc123",
    "x sid_1=abc123 y Bearer abc123!def& fake-pass-0002 sid_1=abc123",
]
_LITERALS = [Literal(f"fake-pass-000{i}", C) for i in range(3)]


def _table(literals: list[Literal]) -> list[str | None]:
    return [mask(value, Declared(tuple(literals))) for value in _TABLE]


def test_the_order_of_the_values_does_not_change_the_output() -> None:
    expected = _table(_LITERALS)
    assert None not in expected
    rng = random.Random(20261222)  # noqa: S311 - a repeatable test table, not a secret
    for _ in range(12):
        shuffled = _LITERALS[:]
        rng.shuffle(shuffled)
        assert _table(shuffled) == expected


def test_the_hash_seed_does_not_change_the_output() -> None:
    runs = {
        seed: subprocess.run(
            [sys.executable, str(Path(__file__)), "--table"],
            env={
                **os.environ,
                "PYTHONHASHSEED": seed,
                "PYTHONPATH": str(Path(__file__).parent.parent),
            },
            capture_output=True,
            text=True,
            check=True,
            timeout=300,
        ).stdout
        for seed in ("0", "1", "42", "4294967295")
    }
    assert len(set(runs.values())) == 1
    assert json.loads(runs["0"]) == _table(_LITERALS)


if __name__ == "__main__" and "--table" in sys.argv:
    sys.stdout.write(json.dumps(_table(_LITERALS)))
