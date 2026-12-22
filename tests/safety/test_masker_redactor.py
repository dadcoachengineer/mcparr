"""The shared masker against the redactor, and against invisible characters (#353, #350).

1. The masker never shows what the redactor hides (#353, the pass bar's item 1). For any text and
   any declared or held values, each character that ``redact(text)`` hides in the text by itself
   (as an adapter off the masker calls it: with what the call holds, and without the declared
   values) is hidden by ``mask()`` too; a marker may be another marker. The oracle lays each
   output over the text in every way it can be laid, and does not use the masker.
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
from mcparr.safety.masker import (
    Category,
    Declared,
    Literal,
    _laid,
    _not_in,
    _union,
    _written,
    hidden,
    mask,
)
from mcparr.safety.redact import (
    REDACTED,
    REDACTED_EMAIL,
    REDACTED_HOST,
    REDACTED_IP,
    REDACTED_URL,
    TRUNCATED,
    HeldSecrets,
    holding,
    redact,
)
from safety.test_masker import FILLER, _left, encoded, name

C = Category.CREDENTIAL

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


def _reaches(text: str, tokens: list[str | None]) -> tuple[list[list[bool]], list[list[bool]]]:
    """reach[i][p]: the first i tokens can end at p; back[i][p]: the rest can start at p."""
    n, k = len(text), len(tokens)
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
    assert reach[k][n], (text, output_of(tokens))
    return reach, back


def output_of(tokens: list[str | None]) -> str:
    return "".join(REDACTED if token is None else token for token in tokens)


def token_places(text: str, output: str) -> list[set[int]]:
    """For each character the output shows, the places of ``text`` it can stand on in some way of
    laying the output over the text (a marker stands for any run, a character on itself)."""
    tokens = _tokens(output)
    reach, back = _reaches(text, tokens)
    return [
        {p for p in range(len(text)) if reach[i][p] and text[p] == t and back[i + 1][p + 1]}
        for i, t in enumerate(tokens)
        if t is not None
    ]


def lay_over(text: str, output: str) -> tuple[list[bool], list[bool]]:
    """For each character of ``text``: whether some way of laying ``output`` over it shows the
    character, and whether some way hides it. A way is a path through the tokens: a character
    token stands on the same character, and a marker on any run of one or more. Both are False
    only where there is no way (the test fails then)."""
    tokens = _tokens(output)
    n = len(text)
    reach, back = _reaches(text, tokens)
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
    return shows, hides


def shows_what_redact_hides(text: str, masked: str, redacted: str) -> list[int]:
    """The places of ``text`` that the redactor hides in every way its output can be laid over the
    text and that the masker's output shows in some way it can be laid: each output is judged by
    what it hides however it is laid, so the masker's output proves the rule by itself."""
    shown_by_redactor, _ = lay_over(text, redacted)
    shown_by_masker, _ = lay_over(text, masked)
    return [at for at in range(len(text)) if not shown_by_redactor[at] and shown_by_masker[at]]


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


def _glued(rng: random.Random, values: list[str]) -> str:
    """A value between short random pieces, with no gap or a character of glue."""
    pieces = [_token(rng, rng.randrange(1, 13)) for _ in range(rng.randrange(1, 4))]
    pieces.insert(rng.randrange(len(pieces) + 1), rng.choice(values) * rng.choice([1, 1, 2, 4]))
    return "".join(piece + rng.choice(_GLUE[:8]) for piece in pieces).rstrip("-_./@=")


_BITS = [
    "-", "_", ".", "=", "@", ":", "/", " ", ",", "&", "%", "+", "?", ";",
    "secret=", "token=", "key=", "password=", "passkey=", "user=", "Bearer ", "secret",
    "[REDACTED]", "[REDACTED-EMAIL]", "[REDACTED-IP]", "[REDACTED-URL]", "[REDACTED-HOST]",
    "[REDACTED", "REDACTED]", "ACTED]", "[RED", "-EMAIL]", "EMAIL]", "zqmcparrheldzq", "zq",
    "ops@mail.example.org", "198.51.100.7", "2001:db8::7", "https://t.example.net/a",
]  # fmt: skip


def _crafted(rng: random.Random, values: list[str]) -> str:
    """Values, repeated and touching, with literal markers and pieces of them, words that take a
    value (``key=``), punctuation, addresses and short words, in any order, with nothing
    between most of them."""
    parts = []
    for _ in range(rng.randrange(2, 8)):
        roll = rng.random()
        if roll < 0.4:
            parts.append(rng.choice(values) * rng.choice([1, 1, 2, 3]))
        elif roll < 0.8:
            parts.append(rng.choice(_BITS))
        else:
            parts.append(_token(rng, rng.randrange(1, 14)))
    return "".join(parts)


def _text(rng: random.Random, values: list[str]) -> str:
    """Pieces joined, most with a value (or a few of it) glued in: before, after, between,
    inside, and in front of more letters and digits."""
    roll = rng.random()
    if roll < 0.35:
        return _crafted(rng, values)
    if roll < 0.55:
        return _glued(rng, values)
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


SEEDS = 1500


def shows_more_than_redact(seed: int, held_share: float) -> tuple[list[int], bool]:
    """The places where ``mask`` shows what ``redact`` alone hides, for the text of ``seed``: some
    of the values held (a share of them) and the others declared, and whether the whole text was
    masked. The redactor holds only what is held."""
    rng = random.Random(seed)  # noqa: S311 - a repeatable test table, not a secret
    values = _values(rng)
    text = _text(rng, values)
    held = [v for v in values if rng.random() < held_share]
    declared = Declared(tuple(Literal(v, C) for v in values if v not in held))
    line = one_line(text)
    with holding(HeldSecrets(held)):
        masked = mask(line, declared)
        redacted = redact(line)
    if masked is None:  # the whole text is masked, which hides all the redactor does
        return [], True
    found = shows_what_redact_hides(strip_invisible(line), strip_invisible(masked), redacted)
    # What the masker shows, with its markers taken out, is some of what the redactor shows.
    if not _subsequence(_MARKS.sub("", strip_invisible(masked)), _MARKS.sub("", redacted)):
        found = [*found, -1]
    return found, False


def _subsequence(part: str, whole: str) -> bool:
    chars = iter(whole)
    return all(char in chars for char in part)


@pytest.mark.parametrize("held_share", [0.0, 0.5])
def test_the_masker_never_shows_what_the_redactor_hides_by_itself(held_share: float) -> None:
    whole = 0
    for seed in range(SEEDS):
        found, all_masked = shows_more_than_redact(seed, held_share)
        assert found == [], (seed, held_share, found)
        whole += all_masked
    assert whole < SEEDS // 4


# Each row is a text the masker once showed more of than the redactor does: the value or values
# declared, the text, and what the masker gives.
PASSKEY = "0123456789abcdef"
ROWS: list[tuple[list[str], str, str | None]] = [
    (
        ["0123456789abcdef"],
        "to ops@mail.example.org-" + "0123456789abcdef" * 4 + "V7EKgtdvuMD6_Xk9Qw8Rt2L failed",
        "to [REDACTED-EMAIL][REDACTED] failed",
    ),
    (
        ["VFDi3"],
        "d74VFDi3VFDi3VFDi3VFDi3db336657adea6b4649bfe57ae917e",
        "[REDACTED]",
    ),
    (
        ["lT9d6"],
        "2lT9d6lT9d6lT9d6lT9d6001:db8::1d9e",
        "[REDACTED]",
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


# Texts an output could be laid over in more than one way: the masker's hidden runs count as
# hidden only where every way hides them, and the redactor's where any way does.
CREDENTIAL = "LKoPhuL2OapnQXRSVDbmEXkCLXcMOzs9"
LAID = [
    ([CREDENTIAL], CREDENTIAL + "-[REDACTED-EMAIL]", None),
    ([CREDENTIAL], CREDENTIAL + "secret=secret=B", "[REDACTED]"),
    # The text written from both outputs could be read as showing an "I" the redactor hides.
    (
        ["CTxTLfyI"],
        "4-GRPCTxTLfyICTxTLfy&#x43&#x54&#x78&#x54&#x4c&#x66&#x79&#x49ICTxTLfyI",
        None,
    ),
    (["fake-HHj5U"], "198.51.100.189-fake-HHj5Ufake-HHj5U", "[REDACTED-IP][REDACTED]"),
]
ROWS += LAID


@pytest.mark.parametrize(("values", "text", "expected"), ROWS)
def test_a_text_the_masker_showed_more_of_than_the_redactor_is_masked_as_it_is(
    values: list[str], text: str, expected: str
) -> None:
    masked = mask(text, Declared(tuple(Literal(v, C) for v in values)))
    assert masked == expected
    if masked is not None:
        assert shows_what_redact_hides(text, masked, redact(text)) == []
    # Nothing of the text that follows an address or a value the redactor hides is shown.
    assert masked is None or "_Xk9" not in masked


def test_nothing_shows_after_the_address_of_the_review_s_example() -> None:
    text = f"to ops@mail.example.org-{PASSKEY * 4}V7EKgtdvuMD6_Xk9Qw8Rt2L failed"
    assert redact(text) == "to [REDACTED-EMAIL][REDACTED] failed"
    masked = mask(text, Declared((Literal(PASSKEY, C),)))
    assert masked == "to [REDACTED-EMAIL][REDACTED] failed"
    assert "_Xk9" not in str(masked)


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
    monkeypatch.setattr(masker, "redact", lambda _: "not the text")
    with holding(HeldSecrets(["fake-held-0000"])):
        assert mask("x" + PASSKEY + "y", Declared((Literal(PASSKEY, C),))) is None


def test_overlapping_hidden_runs_are_one_marker_that_keeps_a_kind_only_one_wrote() -> None:
    text = "0123456789"
    mail, ip, plain = REDACTED_EMAIL, REDACTED_IP, REDACTED
    # Runs that overlap or touch are one run, with the kind they share...
    assert _written(text, [(2, 5, (mail,)), (4, 7, (mail,))]) == f"01{mail}789"
    assert _written(text, [(2, 5, (mail,)), (5, 7, (mail,))]) == f"01{mail}789"
    # ...or the marker for several kinds.
    assert _written(text, [(2, 5, (mail,)), (4, 7, (ip,))]) == f"01{plain}789"
    # A run that one output hides as it stands keeps what that output wrote there.
    assert _written(text, [(2, 7, (mail, plain)), (3, 5, (mail,))]) == f"01{mail}{plain}789"
    # Runs apart stay apart.
    assert _written(text, [(1, 3, (mail,)), (5, 8, (ip,))]) == f"0{mail}34{ip}89"


def test_a_name_an_address_covers_whole_is_one_address() -> None:
    declared = Declared((Literal("fake-pass-0000", C),))
    assert mask("ops@example.org-fake-pass-0000-x", declared) == REDACTED_EMAIL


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
        # A digit is a neighbour as a letter is, and either selector is kept (U+FE0E and U+FE0F).
        ("ab1", f"5ab{ZW}1 {VS}", f"5ab1 {VS}"),
        ("ab1", f"ab{ZW}15 {VS}", f"ab15 {VS}"),
        ("ab1", f"5ab{ZW}1 \ufe0e", "5ab1 \ufe0e"),
        ("ab1", f"ab{ZW}15 \ufe0e", "ab15 \ufe0e"),
        ("ab1", f"ab{ZW}1\ufe0ea", "[REDACTED]\ufe0ea"),
        ("ab1", f"a{ZW}b1\ufe0ea", "[REDACTED]\ufe0ea"),
        ("ab1", f"\ufe0ea{ZW}b1", "\ufe0e[REDACTED]"),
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
    # Here no other view finds the shorter one.
    declared = Declared((Literal("ab", C), Literal("ab1", C)))
    assert mask(f"a{VS}b{VS}1a", declared) == f"[REDACTED]{VS}1a"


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


def test_markers_side_by_side_hide_a_character_each_where_the_next_piece_is_placed() -> None:
    # The two markers hide at least two characters, so the "y" at 2 is not where the piece
    # after them stands: the one at 4 is.
    assert hidden("x1y2y33", f"x{REDACTED}{REDACTED_IP}y{REDACTED}3") == [(1, 4), (5, 6)]
    assert hidden("x12y3y44", f"x{REDACTED}{REDACTED_IP}y{REDACTED}4") == [(1, 5), (4, 7)]


def test_a_piece_in_the_text_twice_makes_the_certain_runs_narrow_and_the_possible_ones_wide() -> (
    None
):
    text, shown = "a1x2x3z", f"a{REDACTED}x{REDACTED}z"
    # The "x" may be either: only what is hidden whichever it is, is certain.
    assert _laid(text, shown, certain=True) == [(1, 2, (REDACTED,)), (5, 6, (REDACTED,))]
    assert _laid(text, shown) == [(1, 4, (REDACTED,)), (3, 6, (REDACTED,))]
    # A run that no way hides all of is left out.
    assert _laid("axxxz", f"ax{REDACTED}xz", certain=True) == [(2, 3, (REDACTED,))]
    assert _laid("axbxz", f"a{REDACTED}xz", certain=True) == [(1, 3, (REDACTED,))]


def test_a_user_name_is_read_exactly_with_a_selector_beside_it_as_it_was() -> None:
    # Held only as a user name, "ab" is found as the redactor finds it, as written: the shown-text
    # word test is for the other values, so "Ab" with a selector after it is not "ab" (14c4c96).
    with holding(HeldSecrets(["ab"], user_names=["ab"])):
        assert mask("Ab\ufe0fx", Declared()) == "Ab\ufe0fx"
        assert mask("AB\ufe0fx", Declared()) == f"{REDACTED}\ufe0fx"
        assert mask("ab\ufe0f x", Declared()) == f"{REDACTED}\ufe0f x"


def test_where_the_masker_and_the_redactor_give_one_output_a_marker_of_the_text_is_kept() -> None:
    # Nothing is laid over the text: the two outputs are the same, so there is nothing to add.
    with holding(HeldSecrets(["fake-held-0000"])):
        assert mask("x [REDACTED] fake-held-0000", Declared()) == "x [REDACTED] [REDACTED]"
        assert mask("x [REDACTED] fake-held-0000 ", Declared((Literal("zzzzzzzz", C),))) == (
            "x [REDACTED] [REDACTED] "
        )


def test_an_output_is_laid_over_its_text_by_the_places_each_piece_can_stand() -> None:
    marks = f"{REDACTED}ba{REDACTED}{REDACTED}"
    both = [(0, 2, (REDACTED,)), (4, 9, (REDACTED, REDACTED))]
    assert _laid("b-bab-bba", marks, certain=True) == both
    assert _laid("b-bab-bba", marks) == both


# --- a text past the redactor's length ------------------------------------------------------------

_UNIT = "Zq7xW9pL" + "x" * 50 + "ops@mail.example.org "
_CUT = Declared((Literal("Zq7xW9pL", C),))


@pytest.mark.parametrize("size", [65_535, 65_536, 65_537, 200_000])
def test_a_text_past_the_redactor_s_length_is_cut_as_it_was_and_shows_no_value(size: int) -> None:
    # The length and the note are what 14c4c96 gave: the text is cut where it was cut, not
    # written whole after the redactor's cut.
    masked = mask((_UNIT * 4000)[:size], _CUT)
    assert masked is not None
    assert "Zq7" not in masked
    assert len(masked) == 13_146
    assert masked.endswith(TRUNCATED)


@pytest.mark.parametrize("after", [0, 3, 4, 5, 300])
def test_a_value_across_the_redactor_s_cut_is_not_shown(after: int) -> None:
    masked = mask("y" * (65_536 - 4) + "Zq7xW9pL" + "z" * after, _CUT)
    assert masked is not None
    assert "Zq7" not in masked
    assert len(masked) == 65_571
    assert masked.endswith(TRUNCATED)


def test_a_cut_text_that_markers_make_longer_is_as_long_as_the_redactor_s() -> None:
    # The cut is of the text, not of what is written: each short address becomes a longer
    # marker, so the output is longer than the cut, and each marker in it is whole.
    text = "Zq7xW9pLZq7xW9pLabcdefgh12 " + "a@b.example " * 6_000
    masked = mask(text, _CUT)
    assert masked is not None
    assert "Zq7" not in masked
    assert len(masked) == len(redact(text)) > 65_536
    assert masked.endswith(TRUNCATED)
    body = masked.removesuffix(TRUNCATED)
    assert body.count("[") == body.count("]") == len(masker._MARKER.findall(body))
