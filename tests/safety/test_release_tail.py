"""A release name's codec and group (``H265-LongExampleGr0up``) is not hidden as a key (#383).

A run the token pass hides shows only if it starts with a known tag and a dash and the group (and
what is before the tag) is under 20 characters, after a dot, white space or a bracket, outside a
URL's query and not after a credential's name. A key of 20 characters or more, after a tag or on
its own, is hidden as it was on 7ee3c2d. All values are fake.
"""

from __future__ import annotations

import itertools
import random
import string
import time

import pytest
from time_limit import within

from mcparr.kinds.common import message, text, unfenced
from mcparr.safety import release_tail
from mcparr.safety.masker import Category, Declared, Literal, mask, mask_text
from mcparr.safety.redact import HeldSecrets, holding, redact

R = "[REDACTED]"
LONG = "LongExampleGr0up"  # 16 characters, the one in the issue
NINE = "ExampleGr0upLongHDx"  # 19: with a dash before it, a run of 20, which a bracket leaves
ALPHABET = string.ascii_letters + string.digits


def key(length: int, seed: int = 1) -> str:
    """A fake key of ``length`` letters and digits with capitals, small letters and digits, that
    changes class on more than a third of the places (what the token pass hides, from 20)."""
    rng = random.Random(seed)  # noqa: S311 - a repeatable fake key, not a secret
    while True:
        value = "".join(rng.choice(ALPHABET) for _ in range(length))
        changes = sum(
            1 for a, b in itertools.pairwise(value) if a.isalnum() and _kind(a) != _kind(b)
        )
        if (
            any(c.isupper() for c in value)
            and any(c.islower() for c in value)
            and any(c.isdigit() for c in value)
            and changes * 3 >= length
        ):
            return value


def _kind(char: str) -> int:
    return 0 if char.isdigit() else 1 if char.isupper() else 2


def every(value: str) -> list[str]:
    """What each of the four functions gives for ``value`` with nothing held, and with a held
    value elsewhere in the text."""
    declared = Declared((Literal("fake-held-0000", Category.CREDENTIAL),))
    outputs = [
        redact(value),
        unfenced(text("svc", "name", value, max_length=2000)),
        mask(value, Declared(())) or "",
        mask_text(value) or "",
    ]
    with holding(HeldSecrets(["fake-held-0000"])):
        held = f"{value} fake-held-0000"
        outputs.append(redact(held).removesuffix(f" {R}"))
        outputs.append(unfenced(message("svc", "name", held)).removesuffix(f" {R}"))
        outputs.append((mask(held, declared) or "").removesuffix(f" {R}"))
        outputs.append((mask_text(held) or "").removesuffix(f" {R}"))
    return outputs


@pytest.mark.parametrize(
    "name",
    [
        f"Show.2160p.WEB.H265-{LONG}",
        f"Show.2160p.WEB.H265-{LONG}.mkv",
        f"Show.S01E01.1080p.WEB.H264-{LONG}[rarbg]",
        f"Grabbed: Show.S01E01.720p.HDTV.x264-{LONG} from the queue",
        f"Show.S01E01.720p.HDTV.XviD-{LONG}",
        f"Movie.2020.1080p.BluRay.HEVC-{LONG}",
        f"Movie.2020.2160p.WEB-DL.AV1-{LONG}",
        f"Movie.2020.2160p.REMUX.AVC-{LONG}",
        f"[WEB H265-{LONG}]",
        f"(WEB x265-{LONG})",
        f"Movie (2020) 1080p BluRay x265-{LONG}",
        f"Movie (2020) 1080p BluRay x265 -{NINE}",
        f"Show - S01E01 - Pilot [WEBDL-1080p][EAC3 5.1][h265]-{NINE}",
        f"Movie (2020) {{tmdb-1234}} [Bluray-1080p][DTS 5.1][x264]-{NINE}",
        f"Movie (2020) (x264)-{NINE}",
        f"Show.S01E01.1080p.WEB.DDP5.1.H.264-{LONG}",
        f"Show.S01E01.1080p.WEB.DDP5.1.H.265-{LONG}",
        f"Show.2160p.UHD.BluRay-{LONG}",
        "Show.2160p.WEB.H265-Gr0upNameOfNineteen",  # 19
        "Show.2160p.WEB.H265-ExampleGr0upHD",
    ],
)
def test_a_release_tail_shows(name: str) -> None:
    assert redact(name) == name
    assert unfenced(text("svc", "name", name, max_length=2000)) == name
    for output in every(name):
        assert R not in output


def test_the_tail_of_a_name_shows_in_the_masker_and_beside_a_held_value() -> None:
    name = f"Show.2160p.WEB.H265-{LONG}"
    assert mask_text(name) == name
    assert mask(name, Declared(())) == name
    with holding(HeldSecrets(["fake-held-0000"])):
        assert redact(f"fake-held-0000 {name}") == f"{R} {name}"
        assert mask_text(f"fake-held-0000 {name}") == f"{R} {name}"


@pytest.mark.parametrize("tag", ["x265", "H264", "H265", "HEVC", "AV1", "XviD", "WEB", "BluRay"])
@pytest.mark.parametrize("length", [20, 21, 24, 32, 40, 64])
@pytest.mark.parametrize("before", [".", " ", "[", "(", "_", "-"])
def test_a_key_of_twenty_or_more_after_a_tag_is_hidden(tag: str, length: int, before: str) -> None:
    value = key(length)
    name = f"Name{before}{tag}-{value}" if before in "_-" else f"Grabbed{before}{tag}-{value}"
    for output in every(name):
        assert value[:20] not in output
        assert R in output


@pytest.mark.parametrize("length", [20, 24, 40, 100])
@pytest.mark.parametrize("before", [".", " ", "[", "-", "=", ":", "/", "_"])
def test_a_key_on_its_own_is_hidden_as_before(length: int, before: str) -> None:
    value = key(length)
    assert value not in redact(f"Show{before}{value}")


@pytest.mark.parametrize("before", ["=", ":", "/", '"', "'", ",", ";", "|", "+", "~"])
def test_a_tag_after_another_mark_stays_hidden(before: str) -> None:
    assert redact(f"Show{before}x265-{LONG}") == f"Show{before}{R}"


@pytest.mark.parametrize("end", ["", " ", ".", "]", ")", "\n"])
def test_a_tag_at_the_start_of_a_text_stays_hidden(end: str) -> None:
    assert redact(f"x265-{LONG}{end}") == f"{R}{end}"


@pytest.mark.parametrize("after", ["=v", " = v", "\t=\tv", "%3Dv", "%3dv"])
def test_a_run_before_an_equals_sign_stays_hidden(after: str) -> None:
    # A name of a parameter, whose value the passes after the token pass hide with its marker.
    assert redact(f"a.x265-{LONG}{after}").startswith(f"a.{R}")
    assert f"{LONG}" not in redact(f"a.x265-{LONG}{after}")


@pytest.mark.parametrize(
    "value",
    [
        f"key x265-{LONG}",
        f"the token is x265-{LONG}",
        f"password: x265-{LONG}",
        f"apikey [x265-{LONG}]",
        f"secret.x265-{LONG}",
        f"passkey (H264-{LONG})",
        f"Password was x265-{LONG}",
        f"Show.2160p x265-{LONG}?a=b",
        f"http://tracker.example/x?name=Show.WEB.H265-{LONG}",
        f"http://tracker.example/x?a=1&name=Show.WEB.H265-{LONG}",
    ],
)
def test_a_tail_after_a_credential_word_or_in_a_query_stays_hidden(value: str) -> None:
    for output in every(value):
        assert f"-{LONG}" not in output


def test_a_name_with_a_word_that_is_not_a_credential_before_the_tail_shows() -> None:
    assert (
        redact(f"The.Key.2005.1080p.BluRay.x265-{LONG}") == f"The.Key.2005.1080p.BluRay.x265-{LONG}"
    )
    assert redact(f"Show is on x265-{LONG}") == f"Show is on x265-{LONG}"


def test_the_limit_is_the_length_the_token_pass_starts_at() -> None:
    assert release_tail.TAIL_LIMIT == 20
    under = key(19, seed=5)
    assert redact(f"Show.WEB.x265-{under}") == f"Show.WEB.x265-{under}"
    assert redact(f"a.{under}") == f"a.{under}"  # no pass hides 19 characters on their own
    over = key(20, seed=5)
    assert redact(f"Show.WEB.x265-{over}") == f"Show.WEB.{R}"


def test_a_run_before_the_tag_of_twenty_or_more_keeps_the_run_hidden() -> None:
    value = key(24)
    assert redact(f"Show.{value}_x265-Grp") == f"Show.{R}"
    assert redact(f"Show.{value}-x265-{LONG}") == f"Show.{R}"
    name = "Dust_and_Rain_S09E22_720p_BluRay_h265-TriLoWaveStarRiRay"
    assert redact(name) == f"{R}"  # joined with underscores, as it was
    short = f"A_{key(8)}_x265-{LONG}"
    assert redact(f"Show.{short}") == f"Show.{short}"


def test_a_text_with_no_tag_is_as_it_was(monkeypatch: pytest.MonkeyPatch) -> None:
    """Without the rule, each text with no tag and a dash gives the same answer: the rule can
    change only a run that starts with one (the yardstick is the redactor with the rule off)."""
    rng = random.Random(383)  # noqa: S311 - a repeatable test table, not a secret
    shapes = [ALPHABET, ALPHABET + "-_", string.hexdigits, ALPHABET + "+/"]
    texts: list[str] = []
    for index in range(3000):
        value = "".join(rng.choice(shapes[index % 4]) for _ in range(rng.randint(16, 90)))
        before = rng.choice([".", " ", "[", "(", "-", "=", ":", "/", "_"])
        texts.append(f"Show{before}{value}")
    shown = [redact(item) for item in texts]
    monkeypatch.setattr(release_tail.Tails, "is_tail", lambda self, start, end: False)
    assert shown == [redact(item) for item in texts]


def test_what_the_rule_shows_is_only_a_run_that_starts_with_a_tag(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    names = [
        f"Show.S01E01.1080p.WEB.H264-{LONG}",
        f"[Grp] Show - 01 [1080p][x265 10bit] x265-{LONG}",
        f"Movie (2020) [Bluray-1080p][DTS 5.1][x264]-{NINE}",
    ]
    shown = [redact(name) for name in names]
    monkeypatch.setattr(release_tail.Tails, "is_tail", lambda self, start, end: False)
    off = [redact(name) for name in names]
    assert shown == names
    assert all(R in item for item in off)


@pytest.mark.timing
@pytest.mark.parametrize(
    "unit",
    [
        f"a.x265-{LONG} ",
        f"a.x265-{LONG}.",
        f"a?x265-{LONG} ",
        f"a.x265-{LONG}&",
        "token x265-" + LONG + " ",
        f"[x264]-{NINE} ",
        "a.x265-" + "A1b2" * 10 + " ",
        "key=a.x265-" + LONG + "?",
    ],
)
def test_a_megabyte_of_tails_takes_linear_time(unit: str) -> None:
    value = unit * (1_000_000 // len(unit))
    short = unit * (100_000 // len(unit))
    start = time.perf_counter()
    redact(short, max_length=len(short))
    small = time.perf_counter() - start
    start = time.perf_counter()
    within(30, lambda: redact(value, max_length=len(value)))
    large = time.perf_counter() - start
    assert large < max(small * 12, 6.0)


@pytest.mark.timing
def test_160000_tails_in_a_text_with_no_query_take_linear_time() -> None:
    # The words with a "?" or an "&" are looked for once, not for each run (a text with none made
    # each run look through the whole text: 25 s against 2 s).
    unit = f".x265-{LONG} "
    small_text = unit * 16_000
    big_text = unit * 160_000
    start = time.perf_counter()
    redact(small_text, max_length=len(small_text))
    small = time.perf_counter() - start
    start = time.perf_counter()
    within(60, lambda: redact(big_text, max_length=len(big_text)))
    large = time.perf_counter() - start
    assert large < max(small * 14, 12.0)


@pytest.mark.parametrize("tag", ["nf", "dl", "dd", "ws", "it"])
def test_a_tag_of_two_letters_is_no_tag(tag: str) -> None:
    # A key holds one between two dashes more often than a tag of three letters or more.
    assert NINE not in redact(f"a.{tag}-{NINE}")
    assert NINE in redact(f"a.x265-{NINE}")


@pytest.mark.parametrize(
    ("name", "shown"),
    [
        (f"a [x264]-{NINE} b", True),
        (f"a (x264) -{NINE} b", True),
        (f"a [nf]-{NINE} b", False),
        (f"a [Zq9xW]-{NINE} b", False),
        (f"a [x264-{NINE} b", True),
    ],
)
def test_a_dash_and_group_after_brackets_is_a_tail_only_when_the_bracket_holds_a_tag(
    name: str, shown: bool
) -> None:
    out = redact(name)
    assert (NINE in out) == shown
