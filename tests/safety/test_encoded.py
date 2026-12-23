"""Held values in Base64 (#365): found as written or encoded, in every place a text is masked."""

from __future__ import annotations

import base64
import gc
import itertools
import json
import random
import re
import subprocess
import sys
import weakref
from collections.abc import Iterator
from pathlib import Path
from typing import Any
from urllib.parse import quote

import pytest

from mcparr.kinds.common import message, text
from mcparr.safety import encoded
from mcparr.safety.encoded import Found, edge, encoded_in, held_in, holds, margin
from mcparr.safety.masker import Declared, mask
from mcparr.safety.redact import (
    HELD_MARK,
    HeldSecrets,
    cut_held,
    held_margin,
    holding,
    redact,
    scrub_held,
    trim_held,
)

PASSWORD = "Tr0ub4dor&3x"
KEY = "fake-api-key-0000"
USER = "plexadmin"
HELD = HeldSecrets([PASSWORD, KEY, USER], user_names=[USER])


def b64(data: str | bytes, *, url: bool = False, pad: bool = True) -> str:
    raw = data.encode() if isinstance(data, str) else data
    out = base64.urlsafe_b64encode(raw) if url else base64.b64encode(raw)
    return out.decode() if pad else out.decode().rstrip("=")


def twice(data: str, **kw: Any) -> str:
    return b64(b64(data, **kw), **kw)


# --- what is found -----------------------------------------------------------------------------

VALUES = [PASSWORD, KEY, "hunter2", "Ab?>~?>~x", "\u00e4rger-Pa\u00dfwort9", "wxyz"]


@pytest.mark.parametrize("value", VALUES)
@pytest.mark.parametrize("before", ["", ":", ".:", "...", "user:"])
@pytest.mark.parametrize("after", ["", ":", ":;", ":more"])
@pytest.mark.parametrize("url", [False, True])
@pytest.mark.parametrize("pad", [False, True])
def test_a_value_is_found_at_each_offset_in_both_alphabets_with_and_without_padding(
    value: str, before: str, after: str, url: bool, pad: bool
) -> None:
    run = b64(before + value + after, url=url, pad=pad)
    line = f"id={run} end"
    assert encoded_in(line, HeldSecrets([value])) == [(3, 3 + len(run))]


@pytest.mark.parametrize("value", VALUES)
@pytest.mark.parametrize("before", ["", ":", ".:"])
@pytest.mark.parametrize("url", [False, True])
@pytest.mark.parametrize("pad", [False, True])
def test_a_value_encoded_twice_is_found(value: str, before: str, url: bool, pad: bool) -> None:
    run = twice(before + value, url=url, pad=pad)
    assert encoded_in(f"k: {run}", HeldSecrets([value])) == [(3, 3 + len(run))]


def test_both_alphabets_are_really_used() -> None:
    runs = [
        b64(before + "Ab?>~?>~x", url=url) for before in ("", "a", "ab") for url in (False, True)
    ]
    assert any("+" in r or "/" in r for r in runs)
    assert any("-" in r or "_" in r for r in runs)


@pytest.mark.parametrize(
    "line",
    [
        f"Authorization: Basic {b64('plexadmin:' + PASSWORD)}",
        f"data:text/plain;base64,{b64('x=1&pw=' + PASSWORD + '&y=2')}",
        f"eyJhbGciOiJub25lIn0.{b64(json.dumps({'k': KEY}), url=True, pad=False)}.sig",
        f"ssh {b64(b'AAAA' + KEY.encode() + b'BBBB')} host",
    ],
)
def test_a_value_inside_a_longer_run_or_a_longer_text_is_found(line: str) -> None:
    assert len(held_in(line, HELD)) == 1


def test_the_whole_run_is_the_place_with_its_padding() -> None:
    run = b64(PASSWORD + "!")
    assert run.endswith("=")
    assert held_in(f"  {run}  ", HELD) == [Found(2, 2 + len(run), True)]
    # Padding ends a run: what follows it is another.
    assert held_in(f"{run}/b", HELD) == [Found(0, len(run), True)]
    # "/" and "-" are characters of a run, and so is what is glued to it.
    bare = b64(PASSWORD + "!!!", url=True)
    assert "=" not in bare
    line = f"a/{bare}-b"
    assert held_in(line, HELD) == [Found(0, len(line), True)]


@pytest.mark.parametrize(
    "prepare",
    [
        quote,
        lambda v: quote(v, safe=""),
        str.upper,
        str.lower,
        lambda v: json.dumps(v)[1:-1],
        lambda v: quote(quote(v, safe=""), safe=""),
    ],
    ids=["quote", "quote-all", "upper", "lower", "json", "quote-twice"],
)
def test_what_is_decoded_is_searched_as_any_text_is(prepare: Any) -> None:
    value = 'Pa ss/w"0rd&x'
    held = HeldSecrets([value])
    run = b64(f"pw={prepare(value)}")
    assert plain(f"pw={prepare(value)}", held)  # the premise: the redactor finds it as written
    assert encoded_in(run, held) == [(0, len(run))]


def plain(line: str, held: HeldSecrets) -> list[tuple[int, int]]:
    return held._plain(line)


def test_a_value_is_found_as_written_too() -> None:
    line = f"pw={PASSWORD} and {b64(PASSWORD)}"
    found = held_in(line, HELD)
    assert [f.encoded for f in found] == [False, True]
    assert line[found[0].start : found[0].end] == PASSWORD


# --- what is not -------------------------------------------------------------------------------


def test_a_value_held_only_as_a_user_name_is_not_looked_for() -> None:
    assert held_in(b64(f"{USER}:x"), HELD) == []
    assert not holds(b64(USER), HELD)
    assert not encoded.enabled(HeldSecrets([USER], user_names=[USER]))


@pytest.mark.parametrize(("value", "found"), [("abc", False), ("abcd", True), ("wxyz", True)])
def test_a_value_is_looked_for_from_four_characters(value: str, found: bool) -> None:
    held = HeldSecrets([value])
    assert holds(f"x {b64('  ' + value + ' ')}", held) is found
    assert encoded.enabled(held) is found


def test_a_value_made_of_invisible_characters_counts_as_what_is_left() -> None:
    assert not encoded.enabled(HeldSecrets(["a\u200bb\u200bc"]))


def test_a_short_value_is_found_as_a_whole_word_only() -> None:
    held = HeldSecrets(["wolf"])
    assert holds(b64("the wolf sleeps"), held)
    assert holds(b64("wolf"), held)
    assert not holds(b64("werewolf"), held)
    assert not holds(b64("wolfpack"), held)
    # A longer value is found inside a word.
    assert holds(b64("xxwolfhound9yy"), HeldSecrets(["wolfhound9"]))


@pytest.mark.parametrize(
    "line",
    [
        "/data/media/Movies/Some Movie (2020)/Some.Movie.2020.1080p.mkv",
        "/config/radarr/config.xml",
        "infoHash: 0123456789abcdef0123456789abcdef01234567 size=1",
        "sha256:" + "ab12" * 16,
        "id=5f0b6a8e-3a4d-4c1e-9a71-0c2d7f9e6b11",
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJl",
        f"Authorization: Basic {b64('someone:else')}",
        f"ssh-ed25519 AAAAC3NzaC1lZDI1NTE5AAAAI{b64(bytes(range(33)))} host",
        f"data:image/png;base64,{b64(bytes(range(90)))}",
        "GetEpisodeFilesByEpisodeIds_IncludeMediaInfo_AndMore_Longer",
    ],
)
def test_text_that_holds_no_value_in_base64_stays_as_it_is(line: str) -> None:
    assert held_in(line, HELD) == []
    assert HELD.scrub(line) == line


def test_the_committed_corpora_hold_nothing_in_base64() -> None:
    data = Path(__file__).parent / "data"
    texts: list[str] = []

    def strings(node: Any) -> Iterator[str]:
        if isinstance(node, str):
            yield node
        elif isinstance(node, list):
            for item in node:
                yield from strings(item)
        elif isinstance(node, dict):
            for key, item in node.items():
                yield key
                yield from strings(item)

    for path in sorted(data.glob("*.json")):
        texts += [t for t in strings(json.loads(path.read_text())) if len(t) < 5000]
    assert len(texts) > 5000
    held = HeldSecrets(
        ["fake-password-0000", "fake-token-0000", "fake-qbit-pass-0000", "mediafake"]
    )
    assert [t for t in texts if holds(t, held)] == []
    # The same texts with an ordinary short password held.
    short = HeldSecrets(["hunter2", "pass", "wolf1234"])
    assert [t for t in texts if holds(t, short)] == []


def test_realistic_lines_with_ordinary_short_values_held_hold_nothing() -> None:
    rng = random.Random(365)  # noqa: S311 - a repeatable test table, not a secret
    words = ["alpha", "movie", "season", "queue", "hunter", "pass", "wolf", "plex", "radarr"]
    held = HeldSecrets(["pass", "wolf", "plex1", "hunter2", "abcd", "test", "root", "1234"])
    lines = []
    for _ in range(3000):
        digest = "".join(rng.choice("0123456789abcdef") for _ in range(rng.choice([32, 40, 64])))
        path = "/".join(rng.choice(words).title() for _ in range(rng.randint(2, 6)))
        lines.append(f"/data/{path}/{rng.choice(words)}.{rng.randint(1, 99)}.mkv {digest}")
    assert [line for line in lines if holds(line, held)] == []


# --- the places a value is found --------------------------------------------------------------


@pytest.mark.parametrize("run", [b64(PASSWORD), b64("pw=" + PASSWORD, url=True), twice(KEY)])
def test_every_masking_function_hides_a_value_in_base64(run: str) -> None:
    line = f"retry failed for {run} twice"
    with holding(HELD):
        assert redact(line) == "retry failed for [REDACTED] twice"
        assert text("svc", "f", line) == "<<untrusted:svc.f>>retry failed for [REDACTED] twice<</>>"
        assert (
            message("svc", "f", line) == "<<untrusted:svc.f>>retry failed for [REDACTED] twice<</>>"
        )
        assert mask(line, Declared()) == "retry failed for [REDACTED] twice"
        masked = text("svc", "f", line, declared=Declared())
        assert masked == "<<untrusted:svc.f>>retry failed for [REDACTED] twice<</>>"
        assert scrub_held(line) == f"retry failed for {HELD_MARK} twice"
        assert HELD.scrub(line, "#") == "retry failed for # twice"
        assert HELD.spans(line) == [(17, 17 + len(run))]


def test_a_json_result_is_scrubbed_and_checked() -> None:
    run = b64(f"user:{PASSWORD}")
    value = {"a": [f"x {run}"], run: "y"}
    dumped = json.dumps(value)
    assert HELD.appears_in(dumped)
    scrubbed = HELD.scrub_json(value)
    assert run not in json.dumps(scrubbed)
    assert not HELD.appears_in(json.dumps(scrubbed))


def test_the_masker_reads_base64_in_each_of_its_views() -> None:
    run = b64(f"user:{PASSWORD}", pad=False)
    broken = run[:7] + "%" + f"{ord(run[7]):02X}" + run[8:]  # one character percent-encoded
    zero_width = run[:9] + "\u200b" + run[9:]
    with holding(HELD):
        assert mask(f"v={broken} z", Declared()) == "v=[REDACTED] z"
        assert mask(f"v={zero_width} z", Declared()) == "v=[REDACTED] z"
        assert holds(broken, HELD) is False  # the redactor reads text as written


@pytest.mark.parametrize("hidden", ["\u200b", "\u00ad", "\ufeff", "\u2060"])
def test_a_run_split_by_an_invisible_character_is_one_run(hidden: str) -> None:
    run = b64(PASSWORD)
    with holding(HELD):
        for at in range(1, len(run)):
            line = f"a {run[:at]}{hidden}{run[at:]} b"
            assert redact(line) == "a [REDACTED] b", at
            assert scrub_held(line) == f"a {HELD_MARK} b", at
        # At the edges, the character stays out of the place or in it, and nothing shows.
        assert redact(f"a {hidden}{run}{hidden} b") == "a [REDACTED] b"


def test_an_invisible_character_that_joins_a_run_to_the_letters_beside_it() -> None:
    run = b64(PASSWORD)
    with holding(HELD):
        assert redact(f"a {run}\u200bxyz b") == "a [REDACTED] b"
        assert redact(f"a xyz\u200b{run} b") == "a [REDACTED] b"


@pytest.mark.parametrize(
    "line",
    [
        "[REDACTED]{run}",
        "{run}[REDACTED-IP]",
        "{run}[REDACTED]{run}",
        f"{HELD_MARK}{{run}}",
        f"{{run}}{HELD_MARK}",
        f"{{run}}{HELD_MARK}{{run}}",
        "[REDACTED]{run}[REDACTED-URL]",
        "REDACTED{run}",
    ],
)
def test_a_run_that_touches_a_marker_hides_whole_and_shows_nothing(line: str) -> None:
    run = b64(PASSWORD)
    text_ = line.format(run=run)
    with holding(HELD):
        out = redact(text_)
        assert run not in out
        assert not any(piece in out for piece in (run[:8], run[-8:]))
        assert set(out.replace("[REDACTED-IP]", "").replace("[REDACTED-URL]", "")) <= set(
            "[REDACTED]"
        )
        assert mask(text_, Declared()) is None or run not in (mask(text_, Declared()) or "")


def test_a_marker_inside_a_run_splits_it_as_any_character_does() -> None:
    # A known limit: Base64 split by other characters is not read.
    run = b64(PASSWORD)
    split = run[:8] + "[REDACTED]" + run[8:]
    assert held_in(split, HELD) == []


# --- a cut ------------------------------------------------------------------------------------


@pytest.mark.parametrize("at", range(0, 40))
def test_a_cut_through_a_run_leaves_no_part_of_it(at: int) -> None:
    run = b64(f"u:{PASSWORD}")
    line = f"x {run} tail"
    with holding(HELD):
        cut = cut_held(line, at)
    if 2 < at < 2 + len(run):
        assert cut == "x " + HELD_MARK
    else:
        assert cut == line[:at]


def test_a_cut_far_inside_a_long_run_finds_a_value_far_before_it() -> None:
    run = "A" * 5000 + b64(PASSWORD) + "A" * 5000
    with holding(HELD):
        # The value is far before the cut and the run holds it: the whole run goes.
        assert cut_held("ab " + run, 7000) == "ab " + HELD_MARK
        assert cut_held("ab " + run, 3) == "ab "
        assert cut_held("ab " + run, 4) == "ab " + HELD_MARK
        assert cut_held("ab " + "A" * 9000, 7000) == "ab " + "A" * 6997


def test_a_cut_after_the_stripped_view_finds_a_run_split_by_an_invisible_character() -> None:
    run = b64(PASSWORD)
    line = "ab " + run[:6] + "\u200b" + run[6:] + " tail"
    with holding(HELD):
        assert cut_held(line, 10) == "ab " + HELD_MARK
        assert cut_held(line, 40) == line


def test_the_margin_covers_a_value_in_base64_encoded_twice() -> None:
    held = HeldSecrets([PASSWORD])
    with holding(held):
        assert held_margin() == margin(held)
    longest = max(held._forms, key=len)
    assert held.longest == len(longest)
    # The longest form, at the widest offset, encoded twice, fits in what is read past a cut.
    assert len(twice("ab" + longest)) <= margin(held)
    # A set with nothing to look for in Base64 reads as far as it always did.
    assert margin(HeldSecrets(["abc"])) == HeldSecrets(["abc"]).longest
    assert margin(HeldSecrets([USER], user_names=[USER])) == len(USER)


def test_a_value_the_margin_reads_past_a_cut_is_found_whole() -> None:
    value = "Zq7!kLm2#Xw9"
    held = HeldSecrets([value])
    run = twice("ab" + value)
    line = "q" * 30 + " " + run
    assert len(run) <= margin(held)
    with holding(held):
        assert cut_held(line, 34) == "q" * 30 + " " + HELD_MARK


# --- a part of a value, where text was cut out of sight ---------------------------------------


@pytest.mark.parametrize("kept", range(2, 24))
@pytest.mark.parametrize("before", ["", "a", "ab", "abc"])
def test_the_end_of_a_run_that_someone_cut_is_trimmed(kept: int, before: str) -> None:
    run = b64(before + PASSWORD + "!")
    line = f"lead {run[:kept]}"
    # What is left holds 6 bits to a character: this many bytes of the value, or all of it.
    in_value = min(max(6 * kept // 8 - len(before), 0), len(PASSWORD))
    with holding(HELD):
        out = trim_held(line, end=True, least=5)
    assert out == (f"lead {HELD_MARK}" if in_value >= 5 else line)


@pytest.mark.parametrize("cut", range(0, 17))
@pytest.mark.parametrize("before", ["", "z", "zz", "zzz"])
def test_the_start_of_a_run_that_someone_cut_is_trimmed(cut: int, before: str) -> None:
    run = b64(before + PASSWORD + "!" * (3 + -(len(before) + len(PASSWORD)) % 3))  # no padding
    line = f"{run[cut:]} (end)"
    # What is left holds the bytes of each whole group, and those of the characters of a part of
    # one that follow the characters cut: the first of those is this byte of the text before it.
    first = 3 * (cut // 4) + cut % 4
    left = len(PASSWORD) - max(first - len(before), 0)
    with holding(HELD):
        out = trim_held(line, start=True, least=5)
    assert out == (f"{HELD_MARK} (end)" if left >= 5 else line), (cut, before)
    assert bool(HELD.spans(line)) is (left == len(PASSWORD)), (cut, before)


def test_a_trim_reads_only_the_run_at_the_edge() -> None:
    run = b64(PASSWORD)
    with holding(HELD):
        # A part of a value in the middle of a text was not cut: it stays.
        assert trim_held(f"x {run[:12]} y", start=True, end=True, least=4) == f"x {run[:12]} y"
        assert trim_held(f"{run[:11]} y", end=True, least=4) == f"{run[:11]} y"


def test_trim_and_cut_do_not_decode_for_the_older_forms() -> None:
    run = b64(PASSWORD)
    older = HELD.as_before
    assert older.scrub(f"a {run}") == f"a {run}"
    assert older.cut(f"a {run} b", 10) == f"a {run} b"[:10]
    assert edge(run[:12], older, 4, end=True) is None
    assert not older.adds_to_before(run)
    assert HELD.adds_to_before(f"a {run}")
    assert not HELD.adds_to_before("a plain line of text")


# --- a length limit ---------------------------------------------------------------------------


@pytest.mark.parametrize("limit", range(1, 30))
def test_a_length_limit_never_shows_a_part_of_a_run(limit: int) -> None:
    run = b64(PASSWORD)
    line = f"abc {run} more words"
    with holding(HELD):
        out = redact(line, max_length=limit)
        shown = text("svc", "f", line, max_length=limit)
    assert run[:6] not in out
    assert shown is not None
    assert run[:6] not in shown


# --- the bound of 0.4.1 -----------------------------------------------------------------------


def test_a_value_found_in_base64_flags_the_bound() -> None:
    from mcparr.safety import redact as redact_module

    run = b64(PASSWORD)
    for line, flagged in ((f"a {run}", True), ("a plain line", False)):
        saw = [False]
        token = redact_module._BOUND.set(saw)
        try:
            HELD._found(line)
        finally:
            redact_module._BOUND.reset(token)
        assert saw[0] is flagged


def test_a_bounded_output_with_a_value_in_base64_is_the_masked_one() -> None:
    from mcparr.safety.redact import held_bounded

    run = b64(f"u:{PASSWORD}")
    with holding(HELD):
        kept = held_bounded(lambda: redact(f"retry {run} ok"), "FALLBACK")
    assert kept == "retry [REDACTED] ok"


def test_a_set_of_values_that_can_only_be_found_in_base64_is_still_bounded() -> None:
    from mcparr.safety.redact import held_bounded

    held = HeldSecrets(["a"])  # no longer than the older forms; nothing in Base64 is looked for
    with holding(held):
        assert held_bounded(lambda: "x", "FALLBACK") == "x"
    plain_only = HeldSecrets(["abcdefgh"])
    assert not plain_only.added
    assert encoded.enabled(plain_only)
    run = b64("zz abcdefgh zz")
    with holding(plain_only):
        assert held_bounded(lambda: redact(f"v {run}"), "FALLBACK") == "v [REDACTED]"


# --- the order of the values and the hash seed ------------------------------------------------


def test_the_order_of_the_values_changes_nothing() -> None:
    values = [PASSWORD, "pass", "word9", "Tr0ub4dor", KEY, "x" * 20]
    lines = [
        b64(f"u:{PASSWORD}:z"),
        twice("pass word9"),
        b64("a pass b") + " " + b64("zword9z"),
        b64("Tr0ub4dor&3x") + b64(KEY),
        "plain pass word9 " + b64("nothing"),
        b64("x" * 20 + "x"),
        b64("[REDACTED]" + PASSWORD),
    ]
    expected = None
    for order in itertools.permutations(values):
        held = HeldSecrets(order)
        got = [(held.spans(line), held.scrub(line), held.cut(line, 9)) for line in lines]
        masked = [held.trim_start(line, least=4) + held.trim_end(line, least=4) for line in lines]
        if expected is None:
            expected = (got, masked)
        assert (got, masked) == expected
        if order[0] == values[2]:
            break  # 120 orders are plenty for the first few; the rest are the same set


def test_the_hash_seed_changes_nothing() -> None:
    script = (
        "import base64, json;"
        "from mcparr.safety.redact import HeldSecrets;"
        "from mcparr.safety import encoded;"
        "b=lambda s: base64.b64encode(s.encode()).decode();"
        "h=HeldSecrets(['Tr0ub4dor&3x','fake-api-key-0000','pass','word9','x'*12]);"
        "ls=[b('u:Tr0ub4dor&3x'), b(b('pass word9')), b('a pass b')+' '+b('zword9z'), b('x'*12)];"
        "print(json.dumps([[h.spans(l), h.scrub(l), encoded.margin(h), h.trim_end(l[:9], least=3)]"
        " for l in ls]))"
    )
    outputs = set()
    for seed in ("0", "1", "42", "random"):
        done = subprocess.run(
            [sys.executable, "-c", script],
            env={"PYTHONHASHSEED": seed, "PATH": ""},
            capture_output=True,
            text=True,
            check=True,
        )
        outputs.add(done.stdout)
    assert len(outputs) == 1


# --- the cost ---------------------------------------------------------------------------------


class _Counting:
    """What :func:`encoded._decoded` reads, in characters, and how often."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self.characters = 0
        self.calls = 0
        original = encoded._decoded

        def counted(segment: str, first: int) -> bytes:
            self.characters += len(segment)
            self.calls += 1
            return original(segment, first)

        monkeypatch.setattr(encoded, "_decoded", counted)


def _held_many() -> HeldSecrets:
    rng = random.Random(1)  # noqa: S311 - a repeatable test table, not a secret
    return HeldSecrets(
        [
            "".join(rng.choice("abcdefghijklmnopqrstuvwxyz0123456789!@#") for _ in range(12))
            for _ in range(20)
        ]
    )


@pytest.mark.parametrize(
    "build",
    [
        lambda n: "A" * n,
        lambda n: b64(random.Random(2).randbytes(n * 3 // 4)),  # noqa: S311
        lambda n: "abcdefg " * (n // 8),
        lambda n: b64(("AAAAAAA " * n)[: n * 3 // 4]),
        lambda n: twice("abcdefg " * (n // 12)),
        lambda n: b64(twice("abcdefg " * (n // 20))),
        lambda n: b64(b64(b64("AAAAAAA " * (n // 12)))),
        lambda n: "AAAAAAAAAA=" * (n // 11),
        lambda n: "A-_" * (n // 3),
    ],
    ids=[
        "one-run",
        "random-run",
        "short-words",
        "nested-short-runs",
        "twice-short-words",
        "three-layers-short-words",
        "three-layers-short-runs",
        "broken-by-padding",
        "url-safe",
    ],
)
@pytest.mark.parametrize("looking", [True, False], ids=["with-look", "no-look"])
def test_the_work_is_linear_in_the_text_whatever_it_decodes_to(
    build: Any, looking: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    counting = _Counting(monkeypatch)
    sizes = (20_000, 40_000, 80_000)
    reads = []
    for n in sizes:
        held = _held_many()  # a fresh search: nothing is remembered from the size before
        decoder = encoded._decoder(held)
        assert decoder is not None
        if not looking:  # every run is read: the most the work can be
            decoder.look = decoder.look_run = re.compile("")
        line = build(n)
        counting.characters = counting.calls = 0
        held_in(line, held)
        reads.append((len(line), counting.characters, counting.calls))
    for length, characters, calls in reads:
        # The first layer reads a text 4 times, and 3 times more at its start (3/4 of its size
        # each time): 5.25 times, then each of those 4 times again, as most as a layer more of
        # the same: at most 21 times the text; one call a run and a start.
        assert characters <= 22 * length + 64, reads
        assert calls <= 14 * (length // 6 + 1) + 14, reads
    if not looking:
        # Twice the text, no more than twice the work, give or take a run.
        assert reads[2][1] <= 2.1 * reads[1][1] + 64
        assert reads[1][1] <= 2.1 * reads[0][1] + 64


def test_a_text_is_searched_once_for_the_calls_that_read_it_again() -> None:
    held = _held_many()
    line = " ".join(b64(f"word{i}-{i * 7}") for i in range(200))
    decoder = encoded._decoder(held)
    assert decoder is not None
    searches: list[int] = []
    inner = decoder._found_in

    def counted(read: list[tuple[str, int]]) -> set[int]:
        searches.append(len(read))
        return inner(read)

    decoder._found_in = counted  # type: ignore[method-assign]
    for _ in range(5):
        held.scrub(line)
        held.spans(line)
        encoded_in(line, held, 10, 50)
        holds(line, held)
    # One search for the first layer, and one for the second, whatever the number of calls.
    assert 0 < len(searches) <= 2


def test_runs_remembered_from_another_text_give_the_same_answer() -> None:
    held = HeldSecrets([PASSWORD])
    run = b64(PASSWORD)
    decoder = encoded._decoder(held)
    assert decoder is not None
    for _ in range(3):
        assert encoded_in(f"a {run}", held) == [(2, 2 + len(run))]
        assert encoded_in(f"b {run[:-4]}", held) == []
        decoder._known.clear()
    for i in range(encoded._KNOWN_RUNS + 10):
        assert encoded_in(f"z{i:06d}abc", held) == []
    assert encoded_in(f"a {run}", held) == [(2, 2 + len(run))]
    assert len(decoder._known) <= encoded._KNOWN_RUNS


def test_a_window_reads_only_the_runs_it_touches() -> None:
    first, second = b64(PASSWORD), b64(KEY)
    line = f"{first} xx {second}"
    assert encoded_in(line, HELD) == [(0, len(first)), (len(first) + 4, len(line))]
    # A run that the window touches is whole, whether or not the window holds all of it.
    assert encoded_in(line, HELD, 2, 5) == [(0, len(first))]
    assert encoded_in(line, HELD, len(first), len(first) + 4) == []
    assert encoded_in(line, HELD, len(first) + 4, len(line)) == [(len(first) + 4, len(line))]
    assert encoded_in(line, HELD, 5, 5) == []
    assert encoded_in(line, HELD, 5, 4) == []


def test_text_of_any_shape_never_raises() -> None:
    rng = random.Random(7)  # noqa: S311 - a repeatable test table, not a secret
    alphabet = "AZaz09+/-_= \n\u200b%[]é"
    held = HeldSecrets([PASSWORD, "pass", KEY])
    for _ in range(3000):
        line = "".join(rng.choice(alphabet) for _ in range(rng.randint(0, 60)))
        held_in(line, held)
        held.scrub(line)
        held.trim_start(line, least=3)
        held.trim_end(line, least=3)
        held.cut(line, rng.randint(0, 40))
        edge(line, held, 3)
        edge(line, held, 3, end=True)


def test_three_layers_and_other_encodings_are_known_limits() -> None:
    assert not holds(b64(twice(PASSWORD)), HELD)
    assert not holds(base64.b32encode(PASSWORD.encode()).decode(), HELD)
    assert not holds(PASSWORD.encode("utf-16").hex(), HELD)
    assert not holds(b64(PASSWORD.encode("utf-16-le")), HELD)
    assert not holds(f"{b64(PASSWORD)[:8]}\n{b64(PASSWORD)[8:]}", HELD)


def test_the_look_at_a_run_leaves_out_nothing_that_reading_it_finds() -> None:
    rng = random.Random(365)  # noqa: S311 - a repeatable test table, not a secret
    pool = "abcxyzABCXYZ0189!@#$%^&*()-_=+[]{};:,.<>?/ \u00e4\u00df\u20ac"
    hits = 0
    for _ in range(60):
        values = [
            "".join(rng.choice(pool) for _ in range(rng.randint(4, 14)))
            for _ in range(rng.randint(1, 4))
        ]
        looked, read = HeldSecrets(values), HeldSecrets(values)
        decoder = encoded._decoder(read)
        assert decoder is not None
        decoder.look = decoder.look_run = re.compile("")
        for _ in range(60):
            value = rng.choice(values)
            junk = "".join(rng.choice(pool) for _ in range(rng.randint(0, 5)))
            body = junk + rng.choice([value, value.upper(), quote(value), json.dumps(value)[1:-1]])
            run = b64(body + junk[::-1], url=rng.random() < 0.5, pad=rng.random() < 0.5)
            if rng.random() < 0.3:
                run = b64(run, url=rng.random() < 0.5, pad=rng.random() < 0.5)
            cut = rng.randint(0, 3) if rng.random() < 0.3 else 0
            line = f"{rng.choice(['', 'k=', ' ', '/'])}{run[cut:]}{rng.choice(['', ' x', '!'])}"
            found = encoded_in(line, read)
            assert encoded_in(line, looked) == found, line
            hits += bool(found)
    # The look is tried on text that has the thing it looks for, in a good share of what it reads.
    assert hits > 500


def test_the_look_leaves_out_most_words_and_keeps_a_value() -> None:
    held = _held_many()
    decoder = encoded._decoder(held)
    assert decoder is not None
    words = [
        "Download",
        "Processing",
        "Configuration",
        "Everything",
        "Movies",
        "Radarr",
        "Sonarr",
        "Prowlarr",
        "Attempting",
        "Unauthorized",
        "Connection",
        "Refused",
        "Timeout",
        "Library",
        "Scanning",
        "Finished",
        "Metadata",
        "Refresh",
        "Indexer",
        "Healthy",
        "Queue",
        "Seeding",
        "Completed",
        "Importing",
        "Upgrade",
        "Cutoff",
        "Profile",
        "Language",
    ]
    assert sum(bool(decoder.look.search(word)) for word in words) <= len(words) // 4
    value = "".join(sorted(held.values))[:30]
    assert decoder.look.search(b64(f"id:{value}", pad=False))


def test_a_run_is_remembered_by_its_text_only_when_it_is_short() -> None:
    held = HeldSecrets([PASSWORD])
    decoder = encoded._decoder(held)
    assert decoder is not None
    encoded_in("x " + b64("a" * 400), held)
    encoded_in("short run here", held)
    assert all(len(segment) <= encoded._KNOWN_LENGTH for segment, _ in decoder._known)
    encoded_in("x " + b64("b" * (encoded._KNOWN_LENGTH * 3 // 4 + 30)), held)
    assert all(len(segment) <= encoded._KNOWN_LENGTH for segment, _ in decoder._known)


def test_the_same_run_at_the_start_of_a_text_is_not_taken_for_one_in_the_middle() -> None:
    # What is left of a cut run can hold a value that the same run, whole, does not.
    held = HeldSecrets([PASSWORD])
    run = b64("x" + PASSWORD + "!!")
    assert encoded_in(run[1:], held) == [(0, len(run) - 1)]
    assert encoded_in(f" {run[1:]}", held) == []
    assert encoded_in(run[1:], held) == [(0, len(run) - 1)]


def test_equal_texts_share_one_reading() -> None:
    held = HeldSecrets([PASSWORD])
    decoder = encoded._decoder(held)
    assert decoder is not None
    first = "".join(["a ", b64(PASSWORD)])
    second = "".join(["a ", b64(PASSWORD)])
    assert first is not second
    assert decoder.table(first) is decoder.table(second)
    assert decoder.table("another text") is not decoder.table(first)


def test_a_value_held_as_a_credential_in_base64_is_masked_where_a_check_is_made() -> None:
    from mcparr.safety.redact import bounded, holds_held

    run = b64(f"u:{PASSWORD}")
    plain_only = HeldSecrets(["abcdefgh"])
    assert not plain_only.added
    assert holds_held(run) is False
    with holding(HELD):
        assert holds_held(f"x {run}") is True
        assert holds_held("x plain words") is False
    # Taken at the output: what shows more than the forms of 0.4.1 would is not given.
    line = f"a {b64('zz abcdefgh zz')} b"
    kept = bounded(plain_only, lambda held: held.scrub(line, "\u00a7"), "FALLBACK")
    assert kept == "FALLBACK"
    nothing = HeldSecrets(["qqq"])  # under 4 characters: nothing is looked for in Base64
    assert not nothing.added
    assert bounded(nothing, lambda held: held.scrub(line, "\u00a7"), "FALLBACK") == line


@pytest.mark.parametrize("cut", [0, 1, 2, 3, 4, 5])
@pytest.mark.parametrize("before", range(0, 8))
def test_a_value_is_found_whole_in_a_run_cut_at_the_start_of_a_text(cut: int, before: int) -> None:
    run = b64("z" * before + PASSWORD + "!!!!")
    # The bytes of a group that follow the characters cut are read, if they are whole: that is
    # each one from the byte numbered like the characters lost in the group (1 or 2).
    first_byte = 3 * (cut // 4) + (cut % 4 if cut % 4 < 3 else 3)
    found = encoded_in(f" {run[cut:]}"[1:], HELD)
    assert bool(found) is (before >= first_byte), (cut, before)


def test_the_end_of_a_run_is_read_from_each_of_the_four_characters_of_a_group() -> None:
    for cut in range(4):
        # The run is cut at both edges, and what is left of it holds the first 9 bytes of the value.
        run = b64("z" * 12 + PASSWORD)[cut:-4]
        line = f"lead {run}"
        assert not HELD.spans(line)
        with holding(HELD):
            assert HELD_MARK in trim_held(line, end=True, least=5), cut


def test_a_character_of_a_value_that_marks_a_separator_does_not_join_two_runs() -> None:
    value = "abcd\x00efgh"
    held = HeldSecrets([value])
    one = b64("zzzzzzzzzz abcd")
    other = b64("efgh zzzzzzzzzz")
    decoder = encoded._decoder(held)
    assert decoder is not None
    assert decoder.separator != "\x00"
    assert encoded_in(f"{one} {other}", held) == []
    assert encoded_in(b64(f"zzzzzzzzzz {value}"), held) != []


def test_a_place_in_a_run_is_held_to_what_each_of_its_bytes_gives() -> None:
    from mcparr.safety.encoded import _look

    look = _look({3: {0x41}})
    assert look.search(b64("AAA"))
    # "B" has the first 6 bits of "A" and 2 more: the character after has bits of the next byte.
    assert look.search(b64("BAA")) is None


# --- the review of #377 -------------------------------------------------------------------------


def test_a_run_whose_first_characters_are_the_end_of_a_value_is_trimmed_whole() -> None:
    # "YWJj" is the end of the value as written (4 characters, over ``least``), and the run it
    # starts decodes to a longer end of it: the larger of the two is hidden, not the first.
    held = HeldSecrets(["pw-abcYWJj"])
    run = "YWJj" + b64("YWJj")
    assert encoded.edge(run, held, 3) is not None
    with holding(held):
        out = trim_held(f"{run} (end)", start=True, least=3)
    assert out == f"{HELD_MARK} (end)"


def test_the_two_ends_of_a_trim_are_both_taken_when_a_text_is_cut_on_both_sides() -> None:
    held = HeldSecrets(["pw-abcYWJj"])
    run = "YWJj" + b64("YWJj")
    with holding(held):
        out = trim_held(f"{run} mid {run}", start=True, end=True, least=3)
    assert out.startswith(HELD_MARK)
    assert "WVdKag" not in out.split(" mid ")[0]


def test_a_padded_run_at_the_end_of_a_cut_text_is_trimmed() -> None:
    run = b64(f"zz{PASSWORD[:5]}")  # "Tr0ub" as bytes, with padding
    assert run.endswith("=")
    with holding(HELD):
        assert trim_held(f"k {run}", end=True, least=3) == f"k {HELD_MARK}"


def test_what_a_run_at_the_start_of_a_text_holds_is_not_remembered_for_one_in_the_middle() -> None:
    value = "Tr0ub4dor&3x"
    run = b64("z" + value + "!!")[1:]  # cut in the middle of a group: whole only at the start
    for order in ([" " + run, run], [run, " " + run]):
        held = HeldSecrets([value])
        got = [bool(encoded_in(text, held)) for text in order]
        assert got == [text == run for text in order], order


def test_a_value_does_not_join_two_runs() -> None:
    held = HeldSecrets(["abcdefgh"])
    # Read from its 4th character, the first run decodes to "zzzzzzzzzzzabcd", where the next
    # run, read from its start, begins with "efgh": joined with nothing between, they hold it.
    one = "AAA" + b64("z" * 11 + "abcd")
    other = b64("efgh" + "z" * 10, pad=False)
    assert encoded_in(f"{one} {other}", held) == []
    # And a run is found where it stands, after others.
    last = b64("z" * 10 + "abcdefgh", pad=False)
    both = f"{one} {last}"
    assert encoded_in(both, held) == [(len(one) + 1, len(both))]


@pytest.mark.parametrize("value", ["wolf", "Pass1", "abcdef", "1234", "k3y-7"])
def test_the_masker_finds_a_short_value_inside_a_longer_decoded_word_as_it_does_in_plain_text(
    value: str,
) -> None:
    held = HeldSecrets([value])
    run = b64(f"some{value}word", pad=False)  # short enough that no other pass hides it
    assert mask(f"v={run} z", Declared()) == f"v={run} z"  # with no value held
    with holding(held):
        # The masker hides a credential of 4 characters or more anywhere (as in plain text)...
        assert mask(f"v={run} z", Declared()) == "v=[REDACTED] z"
        assert mask(f"v=some{value}word z", Declared()) == "v=some[REDACTED]word z"
        # ...and the redactor, as in plain text, only as a whole word.
        assert redact(f"v=some{value}word z") == f"v=some{value}word z"
        assert holds(run, held) is False


def test_a_run_that_holds_a_value_from_its_first_start_is_not_read_from_the_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    held = _held_many()
    values = list(held.values)
    runs = [b64(f"k={values[i % len(values)]}-{i}", pad=False) for i in range(100)]
    counting = _Counting(monkeypatch)
    # The first of these starts the text, so it is also read as one cut: 3 readings, not 4 + 2.
    found = encoded_in(" ".join(runs), held)
    assert len(found) == 100
    assert counting.calls <= 100 + 2
    # A run whose group starts later is still found, by the others.
    counting.calls = 0
    shifted = " ".join(f"xy{r}" for r in runs[:50])
    assert len(encoded_in(shifted, held)) == 50
    assert counting.calls <= 4 * 50


@pytest.mark.parametrize("anywhere", [False, True])
def test_a_held_set_is_freed_after_its_base64_search_was_made(anywhere: bool) -> None:
    """The search is kept in a weak dictionary under its held set, so it must not refer to it."""
    held = HeldSecrets([KEY, PASSWORD])
    assert encoded_in(base64.b64encode(KEY.encode()).decode(), held, anywhere=anywhere)
    gone = weakref.ref(held)
    del held
    gc.collect()
    assert gone() is None


def test_two_runs_beside_each_other_are_not_read_as_one_text() -> None:
    # The first ends in the front of the held value, and the second starts with the rest of it.
    # What is decoded is searched joined, with a character between that no held value has. Each
    # run has letters of the value enough to be read at all.
    held = HeldSecrets(["hunter plum"])
    parts = ("lump hunt men hunter", "plum tree rent hump")
    first, second = (base64.b64encode(part.encode()).decode() for part in parts)
    for between in (" ", "\n", ", "):
        assert encoded_in(f"{first}{between}{second}", held) == []
    whole = base64.b64encode(" ".join(parts).encode()).decode()
    assert len(encoded_in(whole, held)) == 1
