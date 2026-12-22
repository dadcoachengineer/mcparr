"""The shared masker against the redactor, and against invisible characters (#353, #350).

1. The masker never shows what the redactor hides (#353, the pass bar's item 1). For any text and
   any declared or held values, each character that ``redact()`` hides in the text by itself,
   holding all the values (as the adapters off the masker do), is hidden by ``mask()`` too; a
   marker may be another marker. The oracle lays each output over the text in every way it can
   be laid, and does not use the masker.
2. A credential of fewer than 4 visible characters is masked where it stands as a whole word in
   the text as a fence shows it, whatever invisible characters are in or beside it, and still not
   inside a longer word (#350, item 2).
3. A credential written with default-ignorable characters inside a percent, JSON or HTML escape is
   found, at any place in the escape (#350, item 3).
"""

from __future__ import annotations

import random
import re
import string

import pytest

from mcparr.safety import masker
from mcparr.safety.fence import one_line, strip_invisible
from mcparr.safety.masker import Category, Declared, Literal, _not_in, _union, hidden, mask
from mcparr.safety.redact import (
    HELD_MARK,
    REDACTED,
    REDACTED_EMAIL,
    REDACTED_HOST,
    REDACTED_IP,
    REDACTED_URL,
    HeldSecrets,
    holding,
    redact,
    redact_strict,
)
from safety.test_masker import FILLER, _left, encoded, name

C = Category.CREDENTIAL
real_strict = redact_strict

# --- the oracle: where an output can hide a text -------------------------------------------------

_MARKS = re.compile(
    "|".join(
        re.escape(m)
        for m in sorted(
            (REDACTED, REDACTED_URL, REDACTED_EMAIL, REDACTED_IP, REDACTED_HOST), key=len
        )[::-1]
    )
)


def _tokens(output: str) -> list[str | None]:
    """The output as one token for each character it shows, and None for each marker."""
    tokens: list[str | None] = []
    done = 0
    for mark in _MARKS.finditer(output):
        tokens += list(output[done : mark.start()])
        tokens.append(None)
        done = mark.end()
    return [*tokens, *output[done:]]


def lay_over(text: str, output: str) -> tuple[list[bool], list[bool]]:
    """For each character of ``text``: whether some way of laying ``output`` over it shows the
    character, and whether some way hides it. A way is a path through the tokens: a character
    token stands on the same character, and a marker on any run of one or more. Both are False
    only where there is no way (the test fails then)."""
    tokens = _tokens(output)
    n, k = len(text), len(tokens)
    # reach[i][p]: the first i tokens can end at p; back[i][p]: the rest can start at p.
    reach = [[False] * (n + 1) for _ in range(k + 1)]
    back = [[False] * (n + 1) for _ in range(k + 1)]
    reach[0][0] = True
    back[k][n] = True
    for i, token in enumerate(tokens):
        seen = False
        for p in range(n + 1):
            if token is None:
                reach[i + 1][p] = seen
                seen = seen or reach[i][p]
            elif p < n and reach[i][p] and text[p] == token:
                reach[i + 1][p + 1] = True
    for i in range(k - 1, -1, -1):
        token = tokens[i]
        seen = False
        for p in range(n, -1, -1):
            if token is None:
                back[i][p] = seen
                seen = seen or back[i + 1][p]
            elif p < n and text[p] == token and back[i + 1][p + 1]:
                back[i][p] = True
    shows = [False] * n
    hides = [False] * n
    for i, token in enumerate(tokens):
        if token is not None:
            for p in range(n):
                if reach[i][p] and text[p] == token and back[i + 1][p + 1]:
                    shows[p] = True
            continue
        # A marker from p to q hides p..q-1: p is reached, q is not before p and can go on.
        starts = [any(reach[i][: p + 1]) for p in range(n)]
        ends = [any(back[i + 1][p + 1 :]) for p in range(n)]
        for p in range(n):
            hides[p] = hides[p] or (starts[p] and ends[p])
    assert reach[k][n], (text, output)
    return shows, hides


def shows_what_redact_hides(text: str, masked: str, redacted: str) -> list[int]:
    """The places of ``text`` that the redactor hides in every way its output can be laid over the
    text and the masker shows in every way its own can: one is certain."""
    shown_by_redactor, _ = lay_over(text, redacted)
    _, hidden_by_masker = lay_over(text, masked)
    return [at for at in range(len(text)) if not shown_by_redactor[at] and not hidden_by_masker[at]]


def test_the_oracle_lays_an_output_over_a_text_in_every_way() -> None:
    shows, hides = lay_over("a-b-c", f"a-{REDACTED}-c")
    assert (shows, hides) == ([True, True, False, True, True], [False, False, True, False, False])
    # The middle piece "x" stands in either place: neither is certain to be shown or hidden.
    shows, hides = lay_over("a1x2x3z", f"a{REDACTED}x{REDACTED}z")
    assert shows == [True, False, True, False, True, False, True]
    assert hides == [False, True, True, True, True, True, False]
    # Markers side by side hide at least one character each.
    shows, hides = lay_over("xabcy", f"x{REDACTED}{REDACTED_IP}y")
    assert hides == [False, True, True, True, False]
    with pytest.raises(AssertionError):
        lay_over("abc", "abd")


# --- texts: tokens, emails, addresses, URLs, paths and release names, with values glued in ------

_ALNUM = string.ascii_letters + string.digits
_GLUE = ["", "", "-", "_", ".", "@", "/", "=", " ", ":", "&", "?", "%", "+", ","]
_INVISIBLE = ["\u200b", "\ufe0f", "\u00ad", "\U0001d173"]


def _token(rng: random.Random, size: int) -> str:
    return "".join(rng.choice(_ALNUM) for _ in range(size))


def _piece(rng: random.Random) -> str:
    kind = rng.randrange(9)
    if kind == 0:
        return _token(rng, rng.choice([6, 12, 20, 28, 40]))
    if kind == 1:
        return "".join(rng.choice("0123456789abcdef") for _ in range(rng.choice([32, 40, 64])))
    if kind == 2:
        return f"{_token(rng, 5).lower()}@mail.example.{rng.choice(['org', 'com'])}"
    if kind == 3:
        return rng.choice(["192.0.2.", "198.51.100.", "203.0.113."]) + str(rng.randrange(256))
    if kind == 4:
        return rng.choice(["2001:db8::", "2001:db8:1::"]) + format(rng.randrange(1, 9999), "x")
    if kind == 5:
        host = rng.choice(["tracker.example.net", f"u:{_token(rng, 6)}@t.example.org"])
        tail = rng.choice(["", f"?k={_token(rng, 10)}", f"?passkey={_token(rng, 8)}"])
        path = rng.choice(["announce", _token(rng, 12)])
        return f"{rng.choice(['https', 'http'])}://{host}/{path}{tail}"
    if kind == 6:
        return "/" + "/".join(_token(rng, rng.randrange(2, 8)) for _ in range(rng.randrange(1, 4)))
    if kind == 7:
        return ".".join(
            [
                rng.choice(["Show.Name", "Movie.Title"]),
                rng.choice(["S01E02", "2021"]),
                rng.choice(["1080p", "2160p"]),
                rng.choice(["WEB-DL", "BluRay"]),
                "x264-" + _token(rng, 3).upper(),
            ]
        )
    lead = rng.choice(["password=", "token=", "key: ", "Bearer ", "user ", "from ", "to "])
    return lead + _token(rng, 8)


def _values(rng: random.Random) -> list[str]:
    kinds = [
        lambda: _token(rng, 16),
        lambda: _token(rng, 8),
        lambda: "".join(rng.choice("0123456789abcdef") for _ in range(32)),
        lambda: "fake-" + _token(rng, 6),
        lambda: _token(rng, 5),
        lambda: _token(rng, 64),
        lambda: _token(rng, 12),
    ]
    return [rng.choice(kinds)() for _ in range(rng.randrange(1, 4))]


def _text(rng: random.Random, values: list[str]) -> str:
    """Pieces joined, most with a value (or a few of it) glued in: before, after, between,
    inside, and in front of more letters and digits."""
    parts = []
    for _ in range(rng.randrange(1, 5)):
        part = _piece(rng)
        if rng.random() < 0.6:
            value = rng.choice(values) * rng.choice([1, 1, 1, 2, 4])
            how = rng.randrange(5)
            at = rng.randrange(len(part) + 1)
            if how == 0:
                part = value + rng.choice(_GLUE) + part
            elif how == 1:
                part = part + rng.choice(_GLUE) + value
            elif how == 2:
                part = part[:at] + value + part[at:]
            elif how == 3:
                part = part[:at] + rng.choice(_GLUE) + value + rng.choice(_GLUE) + part[at:]
            else:
                part = part[:at] + value + _token(rng, rng.randrange(1, 25)) + part[at:]
        parts.append(part)
    text = rng.choice([" ", " ", "-", "_", "", " / "]).join(parts)
    if rng.random() < 0.2:
        for _ in range(rng.randrange(1, 4)):
            at = rng.randrange(len(text) + 1)
            text = text[:at] + rng.choice(_INVISIBLE) + text[at:]
    return text


SEEDS = 500


def test_the_masker_never_shows_what_the_redactor_hides() -> None:
    masks = whole = 0
    for seed in range(SEEDS):
        rng = random.Random(seed)  # noqa: S311 - a repeatable test table, not a secret
        values = _values(rng)
        text = _text(rng, values)
        # Some values are declared and some held; the redactor holds all of them.
        held = [v for v in values if rng.random() < 0.4]
        declared = Declared(tuple(Literal(v, C) for v in values if v not in held))
        line = one_line(text)
        with holding(HeldSecrets(held)):
            masked = mask(line, declared)
        with holding(HeldSecrets(values)):
            redacted = redact(line)
        if masked is None:  # the whole text is masked, which hides all the redactor does
            whole += 1
            continue
        masks += REDACTED in masked
        # Both are laid over the text with what a fence removes taken out, as the redactor reads it.
        bare = strip_invisible(line)
        found = shows_what_redact_hides(bare, strip_invisible(masked), redacted)
        assert found == [], (seed, values, text, masked, redacted, found)
    assert masks > SEEDS // 2
    assert whole < SEEDS // 4


def test_a_value_held_only_as_a_user_name_is_held_to_the_same_bar() -> None:
    for seed in range(150):
        rng = random.Random(10_000 + seed)  # noqa: S311 - a repeatable test table, not a secret
        values = _values(rng)
        text = _text(rng, values)
        names = values[:1]
        with holding(HeldSecrets(values, user_names=names)):
            masked = mask(one_line(text), Declared())
            redacted = redact(one_line(text))
        if masked is None:
            continue
        bare = strip_invisible(one_line(text))
        found = shows_what_redact_hides(bare, strip_invisible(masked), redacted)
        assert found == [], (seed, values, text, masked, redacted)


# Each row is a text the masker once showed more of than the redactor does: the value or values
# declared, the text, and what the masker gives.
PASSKEY = "0123456789abcdef"
ROWS = [
    (
        ["0123456789abcdef"],
        "to ops@mail.example.org-" + "0123456789abcdef" * 4 + "V7EKgtdvuMD6_Xk9Qw8Rt2L failed",
        "to [REDACTED-EMAIL]_Xk9Qw8Rt2L failed",
    ),
    (
        ["VFDi3"],
        "d74VFDi3VFDi3VFDi3VFDi3db336657adea6b4649bfe57ae917e",
        "[REDACTED]",
    ),
    (
        ["lT9d6"],
        "2lT9d6lT9d6lT9d6lT9d6001:db8::1d9e",
        "[REDACTED][REDACTED-IP]",
    ),
    (
        ["MnWA6"],
        "MnWA6MnWA6MnWA6MnWA60lZMJ42001:db8:1::210f 3N4sM3glIyUGLTppR1MO",
        "[REDACTED]:db8:1::210f [REDACTED]",
    ),
    (
        ["ms5Kd"],
        "9cfa8f985aa6a/ms5Kd881834183abb28d8a09",
        "9cfa8f985aa6a/[REDACTED]",
    ),
    (
        ["5cUfc"],
        "h5cUfc5cUfc5cUfc5cUfcttps://tracker.example.net/VautKieRt0v0",
        "[REDACTED]://tracker.example.net/VautKieRt0v0",
    ),
    (
        ["yv6yN"],
        "tyv6yNyv6yNyv6yNyv6yNXoken=MA5KWMP6 user CsGSfBBt 192.0.2.149",
        "[REDACTED]=[REDACTED] user CsGSfBBt [REDACTED-IP]",
    ),
    (
        ["8ad2ecd5886daf53ba60d48795832098"],
        "2001:db8::13%8ad2ecd5886daf53ba60d48795832098_0118b898ad2ecd5886daf53ba60d48795832098"
        "1CneY542693521181bb31e1873f8f0c9Show.Name.2021.1080p.BluRay.x264-J1P",
        "[REDACTED].Name.2021.1080p.BluRay.x264-J1P",
    ),
    (
        ["fake-NfWSa6"],
        "/qT/fake-NfWSa6fake-NfWSa6_HgVQ242bec7e0c81bfa6e4ffcd6a635ea67a8%fake-NfWSa6",
        "/qT/[REDACTED]",
    ),
    (
        ["StxJh"],
        "ysykz@mail.example.org/StxJhStxJh 198.51.100.11StxJhStxJhStxJhStxJh6",
        "[REDACTED-EMAIL]/[REDACTED] [REDACTED-IP][REDACTED]",
    ),
]


@pytest.mark.parametrize(("values", "text", "expected"), ROWS)
def test_a_text_the_masker_showed_more_of_than_the_redactor_is_masked_as_it_is(
    values: list[str], text: str, expected: str | None
) -> None:
    masked = mask(text, Declared(tuple(Literal(v, C) for v in values)))
    with holding(HeldSecrets(values)):
        redacted = redact(text)
    assert masked is not None
    assert shows_what_redact_hides(text, masked, redacted) == []
    if expected is not None:
        assert masked == expected


def test_an_invisible_character_in_a_masked_run_does_not_change_what_is_masked() -> None:
    declared = Declared((Literal("VFDi3", C),))
    assert (
        mask(f"d74VF{ZW}Di3VFDi3VFDi3VFDi3db336657adea6b4649bfe57ae917e", declared) == "[REDACTED]"
    )
    assert mask("d74VFDi3VFDi3VFDi3VFDi3db336657adea6b4649bfe57ae917e", declared) == "[REDACTED]"


def test_a_name_the_redactor_cannot_be_laid_over_is_masked_whole(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Fail closed (R6): where the redactor's output is not the text with runs replaced, the
    whole text is masked, never a guess at what it hides."""
    monkeypatch.setattr(masker, "_redactor_output", lambda *a, **k: "not the text")
    assert mask("x" + PASSKEY + "y", Declared((Literal(PASSKEY, C),))) is None
    monkeypatch.setattr(masker, "_redactor_output", lambda *a, **k: None)
    assert mask("x" + PASSKEY + "y", Declared((Literal(PASSKEY, C),))) is None


# --- #350, case 1: a short credential as a whole word, as the text is shown -------------------

ZW, VS = "\u200b", "\ufe0f"


@pytest.mark.parametrize(
    ("value", "text", "expected"),
    [
        # The review of #349: removed inside, kept beside.
        ("ab1", f"ab{ZW}1{VS}a", f"[REDACTED]{VS}a"),
        ("ab1", f"a{ZW}b1{VS}a", f"[REDACTED]{VS}a"),
        ("ab1", f"{VS}a{ZW}b1", f"{VS}[REDACTED]"),
        ("ab1", f"x{VS}a{ZW}b{ZW}1{VS}y", f"x{VS}[REDACTED]{VS}y"),
        ("ab1", f"\ufe0eab{ZW}1\ufe0e", "\ufe0e[REDACTED]\ufe0e"),
        ("Ab1", f"AB{ZW}1{VS}1", f"[REDACTED]{VS}1"),
        # Still not inside a longer word, as the text is shown.
        ("ab1", f"xab{ZW}1{VS}a", f"xab1{VS}a"),
        ("ab1", f"ab{ZW}1c", "ab1c"),
        ("ab1", f"ab{ZW}1{ZW}{VS}c", f"[REDACTED]{VS}c"),
        ("ab1", f"ab{ZW}1{ZW}c", "ab1c"),
        ("ab1", f"1ab{ZW}1", "1ab1"),
        # A letter behind a character a fence removes is a neighbour as the text is shown.
        ("ab1", f"a{ZW}b1{ZW}c{VS}", f"ab1c{VS}"),
        ("ab1", f"{VS}c{ZW}a{ZW}b1", f"{VS}cab1"),
        ("ab1", f"ab{ZW}1_", "[REDACTED]_"),
        # As before: no invisible character beside, or whole in the text.
        ("ab1", f"x ab{ZW}1 y", "x [REDACTED] y"),
        ("ab1", f"ab1{VS}a", f"[REDACTED]{VS}a"),
        ("ab1", "xab1y ab1", "xab1y [REDACTED]"),
        # A character of 4 or more is masked in a word, as before.
        ("ab12", f"xab{ZW}12{VS}y", "x[REDACTED]" + VS + "y"),
    ],
)
def test_a_short_credential_is_masked_as_a_whole_word_in_the_text_as_it_is_shown(
    value: str, text: str, expected: str
) -> None:
    assert mask(text, Declared((Literal(value, C),))) == expected
    with holding(HeldSecrets((value,))):
        assert mask(text, Declared()) == expected


def test_a_short_credential_beside_a_kept_character_is_found_as_each_short_form_at_a_place() -> (
    None
):
    # "a-1" and "a" both stand at the start; only the shorter is a whole word, so the longer form
    # that is not must not hide the shorter that is.
    declared = Declared((Literal("a-1", C), Literal("a", C)))
    assert mask(f"a{VS}-1x a{ZW}-{VS}2", declared) == f"[REDACTED]{VS}-1x [REDACTED]-{VS}2"


# --- #350, case 2: invisible characters inside an escape --------------------------------------

_SPLITS = (VS, ZW)
# Escapes only: the forms that hold one.
_ESCAPE = re.compile(r"%[0-9A-Fa-f]{2}|\\u[0-9a-fA-F]{4}|\\[\"\\/bfnrt]|&#?[0-9A-Za-z]+;?")


def _across_the_escapes(form: str) -> list[str]:
    """``form`` with each split character at each place inside an escape of it, ends too."""
    cases = []
    for match in _ESCAPE.finditer(form):
        for at in range(match.start() + 1, match.end()):
            cases += [form[:at] + split + form[at:] for split in _SPLITS]
    return cases


@pytest.mark.parametrize(
    "value",
    ["fake-password-0000", 'p@ss:w/rd&<0>"\u00e9%', "s3cr3t!", "Stra\u00dfe-\ufb01x9"],
)
def test_a_credential_in_an_escape_split_by_an_invisible_character_is_masked(value: str) -> None:
    declared = Declared((Literal(value, C),))
    forms = [case for form in encoded(value) for case in _across_the_escapes(form)]
    assert len(forms) > 200
    for form in forms:
        written = FILLER * 3 + form + FILLER * 3
        assert _left(name(written, declared)) == "", form
    with holding(HeldSecrets((value,))):
        for form in forms[::7]:
            assert _left(name(FILLER + form + FILLER, Declared())) == "", form


@pytest.mark.parametrize(
    "escape",
    [
        f"%2{VS}D",
        f"%{ZW}2D",
        f"%2{ZW}d",
        f"\\u00{ZW}2d",
        f"\\{ZW}u002d",
        f"\\u{VS}002D",
        f"&#4{VS}5;",
        f"&#x{ZW}2d;",
        f"&#x2{VS}d;",
        f"&{ZW}#45;",
        f"&#45{ZW};",
        f"&#0{ZW}00045;",
    ],
)
def test_each_escape_of_a_hyphen_split_by_an_invisible_character_is_decoded(escape: str) -> None:
    value = "fake-key-12345"
    written = "x " + value.replace("-", escape) + " y"
    assert mask(written, Declared((Literal(value, C),))) == "x [REDACTED] y"
    with holding(HeldSecrets((value,))):
        assert mask(written, Declared()) == "x [REDACTED] y"


def test_a_named_reference_split_by_an_invisible_character_is_decoded() -> None:
    value = "a&b-key"
    written = f"x a&am{ZW}p;b-key y"
    assert mask(written, Declared((Literal(value, C),))) == "x [REDACTED] y"


# --- the laying of an output over a text, and failing closed ----------------------------------


@pytest.mark.parametrize(
    ("text", "shown", "runs"),
    [
        ("abc", "abc", []),
        ("abcdef", f"ab{REDACTED}ef", [(2, 4)]),
        ("abcdef", f"{REDACTED}def", [(0, 3)]),
        ("abcdef", f"abc{REDACTED}", [(3, 6)]),
        # Markers side by side hide a character each, and are one run.
        ("abcdef", f"a{REDACTED}{REDACTED_IP}f", [(1, 5)]),
        # A piece the text holds twice: the run is as wide as either place makes it.
        ("a1x2x3z", f"a{REDACTED}x{REDACTED}z", [(1, 4), (3, 6)]),
        # A text the redactor cut: read as far as it goes.
        ("abcdefgh", f"ab{REDACTED}ef…[truncated before redaction]", [(2, 4)]),
        ("abcdefgh", "abcd…[truncated before redaction]", []),
    ],
)
def test_an_output_is_laid_over_its_text(
    text: str, shown: str, runs: list[tuple[int, int]]
) -> None:
    assert hidden(text, shown) == runs


@pytest.mark.parametrize(
    ("text", "shown"),
    [
        ("abc", "abd"),
        ("abc", "ab"),
        ("abc", f"x{REDACTED}"),
        ("abc", f"{REDACTED}x"),
        ("abcdef", f"a{REDACTED}xz{REDACTED}f"),
        # No room for a marker's character.
        ("ab", f"ab{REDACTED}"),
        ("ab", f"a{REDACTED}{REDACTED_IP}b"),
    ],
)
def test_an_output_that_is_not_its_text_with_runs_replaced_is_not_laid_over_it(
    text: str, shown: str
) -> None:
    assert hidden(text, shown) is None


def test_runs_are_joined_and_taken_from_each_other() -> None:
    assert _union([(4, 6), (0, 2), (1, 3), (6, 7)]) == [(0, 3), (4, 7)]
    assert _not_in([(0, 10)], [(2, 4), (6, 8)]) == [(0, 2), (4, 6), (8, 10)]
    assert _not_in([(0, 3), (5, 9)], [(1, 6)]) == [(0, 1), (6, 9)]
    assert _not_in([(2, 4)], [(0, 9)]) == []


class _Shapes:
    """``redact_strict``, with the outputs from the nth call on given: for a masker whose second
    reading of the shapes shows what it should hide."""

    def __init__(self, outputs: list[str | None]) -> None:
        self.outputs = outputs
        self.calls = 0

    def __call__(self, text: str) -> str | None:
        self.calls += 1
        return real_strict(text) if self.calls == 1 else self.outputs[self.calls - 2]


def _glued() -> tuple[str, Declared]:
    return "d74VFDi3VFDi3VFDi3VFDi3db336657adea6b4649bfe57ae917e", Declared((Literal("VFDi3", C),))


def test_where_masking_the_extra_characters_shows_another_the_marks_of_all_are_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text, declared = _glued()
    seen = real_strict("d74" + HELD_MARK + "db336657adea6b4649bfe57ae917e")
    shapes = _Shapes([seen, "[REDACTED]"])
    monkeypatch.setattr(masker, "redact_strict", shapes)
    assert mask(text, declared) == "[REDACTED]"
    assert shapes.calls == 3


def test_where_the_marks_of_all_show_another_the_whole_text_is_masked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text, declared = _glued()
    seen = real_strict("d74" + HELD_MARK + "db336657adea6b4649bfe57ae917e")
    monkeypatch.setattr(masker, "redact_strict", _Shapes([seen, seen]))
    assert mask(text, declared) is None
    monkeypatch.setattr(masker, "redact_strict", _Shapes([None, None]))
    assert mask(text, declared) is None


def test_where_the_shapes_gave_no_text_that_lies_over_the_line_the_whole_text_is_masked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text, declared = _glued()
    monkeypatch.setattr(masker, "redact_strict", lambda _: "not the text")
    assert mask(text, declared) is None


def test_more_declared_values_than_the_redactor_can_be_held_to_mask_the_whole_text(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    text, declared = _glued()
    assert mask(text, declared) == "[REDACTED]"
    monkeypatch.setattr(masker, "_MOST_VALUES", 0)
    assert mask(text, declared) is None
