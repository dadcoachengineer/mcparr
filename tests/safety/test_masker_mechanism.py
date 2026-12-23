"""The mechanism of step 3 of #333 (PR 3): one held-only masker, a form for line breaks, a switch.

1. One masker for the values a call holds, built once and kept only as long as the held set.
2. ``mask_text(lines=True)`` keeps a text's line breaks, and a cut never splits a marker.
3. The switch (``use_masker``) is off for every kind, and off means main's output, byte for byte;
   on, a realistic text is masked as on main and the held values are found in every encoding the
   owner pinned.
4. The masker lets go of the space a pass writes after a header's colon, also where a text does
   not fall back: a text that main masked whole is masked in part, and hides all the redactor
   hides.
5. The cost of 1,500 ``text()`` calls with 5 held values is at most 1.5 times main's.
"""

from __future__ import annotations

import gc
import html
import importlib
import json
import pkgutil
import re
import sys
import threading
import time
import urllib.parse
import weakref
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from masking_timing import bound

import mcparr.kinds
from mcparr.kinds import common
from mcparr.safety import masker
from mcparr.safety.fence import TRUNCATION_MARKER, fence, one_line
from mcparr.safety.masker import (
    MARKERS,
    Category,
    Declared,
    held_masker,
    mask,
    mask_text,
)
from mcparr.safety.redact import TRUNCATED, HeldSecrets, holding, redact

KEY = "fake-key-0000-AbC123xyz"
PASSWORD = "fake-pass-1111"


@pytest.fixture
def moved(monkeypatch: pytest.MonkeyPatch) -> str:
    """A kind that has moved to the masker."""
    monkeypatch.setattr(common, "_MASKER_KINDS", {"svc"})
    return "svc"


def _text(service: str, value: str, max_length: int = 500) -> str | None:
    return common.text(service, "field", value, max_length=max_length)


# --- 1. one masker for the values held ---


def test_the_masker_for_the_held_values_is_built_once(monkeypatch: pytest.MonkeyPatch) -> None:
    built: list[int] = []

    class Counting(masker.Masker):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            built.append(1)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(masker, "Masker", Counting)
    held = HeldSecrets([KEY, PASSWORD])
    with holding(held):
        for n in range(200):
            mask_text(f"title {n} with {KEY}")
    assert sum(built) == 1
    assert held_masker(held) is held_masker(held)
    # Another held set, or another policy, is another masker.
    assert held_masker(HeldSecrets([KEY, PASSWORD])) is not held_masker(held)


def test_the_masker_ends_with_the_held_set() -> None:
    held = HeldSecrets([KEY])
    found = held_masker(held)
    assert found.spans(f"a {KEY} b")
    gone = weakref.ref(held)
    before = len(masker._HELD_ONLY)
    del held
    gc.collect()
    assert gone() is None
    # At least this one's: a held set that an earlier test left in a reference cycle goes in the
    # same collection, and takes its masker with it, so the count may fall by more than one.
    assert len(masker._HELD_ONLY) <= before - 1


def test_nothing_held_is_one_masker_that_finds_nothing() -> None:
    assert held_masker(None) is held_masker(HeldSecrets([]))
    assert held_masker(None).spans(f"a {KEY} b") == []
    assert mask_text(f"a {KEY} b") == redact(f"a {KEY} b")


@pytest.mark.parametrize("lines", [False, True])
def test_mask_text_ends_with_the_last_step_as_mask_and_redact_do(lines: bool) -> None:
    """#379: the passes run to their answer, every pick included, and the step runs over it, so a
    text with nothing held is masked as :func:`redact` masks it (#357, #364)."""
    for value in (
        "user:hunter2x!tail@192.0.2.1",
        "app:hunter2x@postgres:5432",
        "password=a&b next",
    ):
        assert mask_text(value, lines=lines) == redact(value) == mask(value, Declared())
        assert "hunter2x" not in str(mask_text(value, lines=lines))
        assert "a&b" not in str(mask_text(value, lines=lines))


def test_mask_text_cuts_where_the_text_without_the_step_is_cut() -> None:
    """The cut falls where it falls without the last step, and the step is laid over what is
    left (#379): a cut of the text before the step would show the front of a password the step
    hides whole, and a cut of the stepped text would show text that the cut did not."""
    value = "user:hunter2x!tail@192.0.2.1"
    for limit in range(1, len(value)):
        cut = mask_text(value, max_length=limit)
        assert cut is not None
        assert len(cut.removesuffix(TRUNCATION_MARKER)) <= limit, (limit, cut)
        assert "hunter2x" not in cut, (limit, cut)
        assert "tail" not in cut, (limit, cut)


# --- 2. lines ---

_TRACEBACK = (
    "Traceback (most recent call last):\n"
    '  File "/app/sync.py", line 3, in go\n'
    f"    raise ValueError('bad token {KEY}')\n"
    f"ValueError: bad token {KEY}\r\n"
    "Request to nas.example.net failed\n"
)


def test_a_text_with_line_breaks_keeps_them() -> None:
    with holding(HeldSecrets([KEY, PASSWORD])):
        masked = mask_text(_TRACEBACK, lines=True)
        assert masked == redact(_TRACEBACK)
        assert masked is not None
        assert masked.count("\n") == _TRACEBACK.count("\n")
        assert KEY not in masked
        # The default is the one line a fence shows.
        assert mask_text(_TRACEBACK) == mask(_TRACEBACK, Declared())
        assert "\n" not in str(mask_text(_TRACEBACK))


def test_a_text_with_line_breaks_masks_a_value_the_redactor_does_not_know() -> None:
    value = f"line one\nPassword: {PASSWORD}\nuser {KEY.upper()} last"
    with holding(HeldSecrets([KEY, PASSWORD])):
        masked = mask_text(value, lines=True)
    assert masked == "line one\nPassword: [REDACTED]\nuser [REDACTED] last"


def test_a_cut_never_splits_a_marker() -> None:
    value = f"head {KEY} middle {PASSWORD} tail\nend " + "x" * 20
    with holding(HeldSecrets([KEY, PASSWORD])):
        full = mask_text(value, lines=True)
        assert full is not None
        spans = [m.span() for m in re.finditer("|".join(re.escape(m) for m in MARKERS), full)]
        assert len(spans) == 2
        for limit in range(1, len(full) + 2):
            cut = mask_text(value, lines=True, max_length=limit)
            assert cut is not None
            if limit >= len(full):
                assert cut == full
                continue
            # A cut text ends with the notice a fence puts, as `text` does.
            assert cut.endswith(TRUNCATION_MARKER)
            kept = cut.removesuffix(TRUNCATION_MARKER)
            assert len(kept) <= limit
            assert full.startswith(kept)
            assert not any(start < len(kept) < end for start, end in spans), (limit, cut)


# --- a long text ---


def test_the_redactor_cuts_a_long_text_at_65536_and_the_masker_reads_all_of_it() -> None:
    near = f"{PASSWORD} " + "word " * 20_000 + f"{KEY} " + "word " * 100_000
    assert len(near) > 262_144
    with holding(HeldSecrets([KEY, PASSWORD])):
        masked = mask_text(near)
        assert masked == redact(one_line(near))
    assert masked is not None
    assert masked.endswith(TRUNCATED)
    assert PASSWORD not in masked
    assert len(masked) < 65_536 + 100


# --- 3. the switch ---


def _every_kind() -> Iterator[str]:
    for module in pkgutil.iter_modules(mcparr.kinds.__path__):
        importlib.import_module(f"mcparr.kinds.{module.name}")
        yield module.name


# The kinds step 3's PR 4 moves, in its three groups, and Tdarr (step 5), Docker (step 6) and
# autobrr (step 7) (#333). Kuma and qBittorrent declare their values, so they never use the switch.
PR4_KINDS = frozenset(
    {"sonarr", "radarr", "prowlarr", "bazarr", "recyclarr"}
    | {"plex", "tautulli", "seerr", "maintainerr", "kometa"}
    | {"readmeabook", "calibreweb", "openaudible", "qbitmanage"}
    | {"docker"}
    | {"tdarr"}
    | {"autobrr"}
)


def test_only_the_kinds_of_pr_4_have_moved() -> None:
    assert list(_every_kind())
    assert common._MASKER_KINDS <= PR4_KINDS


def test_use_masker_moves_a_kind_and_only_that_kind(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common, "_MASKER_KINDS", set())
    common.use_masker("svc")
    assert common._MASKER_KINDS == {"svc"}  # noqa: SIM300
    used: list[str] = []
    real = mask_text

    def spy(value: str, **kwargs: Any) -> str | None:
        used.append(value)
        return real(value, **kwargs)

    monkeypatch.setattr("mcparr.kinds.common.mask_text", spy)
    common.text("svc", "field", "a title")
    common.message("svc", "field", "a message")
    common.text("other", "field", "a title")
    common.text("svc", "field", "a title", declared=Declared())
    assert used == ["a title", "a message"]


_ROWS: list[dict[str, Any]] = json.loads(
    (Path(__file__).parent / "data" / "masker_main_6e5bef9.json").read_text()
)
# The 350 realistic lines of the table that declare nothing: the text of any kind, as each holds
# values (a password, a user name, an address, an email, a login).
_REALISTIC = [row for row in _ROWS[:364] if not row["declared"]]


def _kind_output(on: bool, row: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> str | None:
    monkeypatch.setattr(common, "_MASKER_KINDS", {"svc"} if on else set())
    held = HeldSecrets(row["held"], watch=row["watch"], user_names=row["user_names"])
    with holding(held):
        return _text("svc", row["text"])


def test_a_realistic_line_is_masked_as_on_main_with_the_switch_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert len(_REALISTIC) == 350
    different = [
        row["text"]
        for row in _REALISTIC
        if _kind_output(False, row, monkeypatch) != _kind_output(True, row, monkeypatch)
    ]
    assert different == []


def test_the_switch_off_is_the_redactor_byte_for_byte(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(common, "_MASKER_KINDS", set())
    value = f"Request failed for {KEY} at nas.example.net\nBearer abc123!2001:db8::1"
    with holding(HeldSecrets([KEY])):
        assert _text("svc", value) == fence("svc", "field", redact(one_line(value)))


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        # A held credential an app writes back as HTML character references, which main shows.
        (f"<p>Invalid token {KEY.replace('-', '&#45;')}</p>", "<p>Invalid token [REDACTED]</p>"),
        # A held credential in any other case.
        (f"login {KEY.upper()} refused", "login [REDACTED] refused"),
        # Percent-encoded in UTF-8, and with a JSON escape.
        (f"GET /x?key={KEY.replace('-', '%2D')} 401", "GET /x?key=[REDACTED] 401"),
        ('{"key": "' + KEY.replace("-", "\\u002d") + '"}', '{"key": [REDACTED]}'),
    ],
)
def test_a_held_credential_is_masked_in_the_encodings_the_owner_pinned(
    value: str, expected: str, moved: str
) -> None:
    with holding(HeldSecrets([KEY])):
        shown = _text(moved, value)
    assert shown is not None
    assert common.unfenced(shown).replace("&lt;", "<").replace("&gt;", ">") == expected


def test_a_held_value_that_a_line_break_splits_is_masked(moved: str) -> None:
    # A fence makes one line of the text, so the masker has to read it as one line too.
    with holding(HeldSecrets(["pass word99"])):
        assert _text(moved, "x pass\nword99 y") == fence(moved, "field", "x [REDACTED] y")


@pytest.mark.parametrize(
    ("value", "expected"),
    [
        ("sid_1=abc123", "[REDACTED]"),
        ("@ sid_1=abc123", "@ [REDACTED]"),
        ("title sid_1=abc123 end", "title [REDACTED] end"),
    ],
)
def test_a_session_cookie_that_main_shows_is_masked_with_nothing_held(
    value: str, expected: str, moved: str
) -> None:
    assert _text(moved, value) == fence(moved, "field", expected)
    assert "abc123" in _text("not_moved", value)  # type: ignore[operator]


def test_a_text_the_masker_cannot_read_is_masked_whole(moved: str) -> None:
    # A marker of the text's own beside a shape that falls back.
    value = "sid_1=abc123 [REDACTED] Bearer abc123!2001:db8::1"
    with holding(HeldSecrets([KEY])):
        shown = _text(moved, value)
    assert shown is not None
    assert "abc123" not in shown


# --- 4. the space after a header's colon ---

_HEADERS = [
    "Plex Media Server on nas.example.net: X-Plex-Token:abc123",
    "Plex Media Server on nas.example.net: Cookie:SID=abc123 and more",
    "plexAuthorization:Bearer abcdef123456",
    "Backup of plex done: X-Api-Key:abc123xyz",
]


@pytest.mark.parametrize("value", _HEADERS)
def test_a_header_without_a_space_after_its_colon_is_masked_in_part(value: str, moved: str) -> None:
    with holding(HeldSecrets(["plex"])):
        masked = mask(value, Declared())
        shown = mask_text(value)
        redacted = redact(value)
        text_shown = _text(moved, value)
    assert masked is not None
    assert shown == masked
    assert text_shown is not None
    assert text_shown != fence("svc", "field", "[REDACTED]")
    # What the redactor hides, the masker hides: the value after the colon, whichever it is.
    for secret in ("abc123", "abc123xyz", "abcdef123456"):
        if secret in value and secret not in redacted:
            assert secret not in masked
    assert "plex" not in masked.lower()
    assert re.search(r": \[REDACTED\]|Token:\[REDACTED\]|Key:\[REDACTED\]", masked)


def test_the_example_of_the_review() -> None:
    value = "Plex Media Server on nas.example.net: X-Plex-Token:abc123"
    with holding(HeldSecrets(["plex"])):
        assert redact(value) == "Plex Media Server on nas.example.net: X-Plex-Token: [REDACTED]"
        assert mask(value, Declared()) == (
            "[REDACTED] Media Server on nas.example.net: X-[REDACTED]-Token:[REDACTED]"
        )


# Crafted lines whose output changes from main's, for Uptime Kuma and qBittorrent, which declare
# values: a header with no space after the colon, in a text with a short held credential, hid the
# whole text. (The table of ``test_masker_main.py`` has six more, and ``test_masker_words.py``
# five.)
_KUMA_AND_QBITTORRENT = [
    (
        "Plex Media Server on nas.example.net: Cookie:abc123",
        "[REDACTED] Media Server on nas.example.net: Cookie: [REDACTED]",
    ),
    ("plexCookie:abc123 done plex", "[REDACTED]Cookie: [REDACTED]"),
    ("plexCookie:\u3000", "[REDACTED]Cookie: [REDACTED]"),
]


@pytest.mark.parametrize(("value", "expected"), _KUMA_AND_QBITTORRENT)
def test_a_crafted_header_in_kuma_and_qbittorrent_is_masked_in_part(
    value: str, expected: str
) -> None:
    declared = Declared((masker.Literal("declared-0000", Category.CREDENTIAL),))
    with holding(HeldSecrets(["plex"])):
        assert mask(value, declared) == expected
        assert common.text("kuma", "monitor.name", value, declared=declared) == fence(
            "kuma", "monitor.name", expected, whole=MARKERS
        )


_FIELDS = ["Cookie", "Set-Cookie", "Authorization", "X-Api-Key", "X-Plex-Token", "X-Emby-Token"]
_SEPARATORS = [":", " :", "\u00a0:", ":\u00a0"]
_VALUES = ["abc123", "Bearer abc123xyz", "SID=abc123zzz; a=b", ""]
_BEFORE = ["", "Plex Media Server on nas.example.net: ", "plex", "Backup of plex done; "]
_AFTER = ["", " done plex", "\u3000"]


def test_a_header_text_shows_nothing_the_redactor_hides() -> None:
    """The yardstick is ``redact`` of the same text with the same values held: each word of the
    value that it hides is hidden, and a text it leaves alone is not hidden whole."""
    words = ("abc123", "abc123xyz", "abc123zzz")
    whole = parted = 0
    with holding(HeldSecrets(["plex"])):
        for field in _FIELDS:
            for separator in _SEPARATORS:
                for value in _VALUES:
                    for before in _BEFORE:
                        for after in _AFTER:
                            line = f"{before}{field}{separator}{value}{after}"
                            masked = mask_text(line)
                            redacted = redact(line)
                            if masked is None:
                                whole += 1
                                continue
                            parted += 1
                            for word in words:
                                if word in line and word not in redacted:
                                    assert word not in masked, line
    assert parted > 0
    assert whole < parted // 10


# --- 5. the cost ---

_TITLES = [
    "The Lost Harbor (2021)",
    "Spider-Example: No Way Out",
    "Show.Name.S02E05.1080p.WEB-DL.DDP5.1.H.264-GRP",
    "Request to http://indexer.example.net/api failed: connection refused (HTTP 503)",
    "Unable to import: no files found at /data/media/Movies/Example (2019)",
]
_HELD = ["fk-apikey-8Qw2LmZp7XtR4vWc", "Passw0rd-fake-Long-0001", "radarr-api-ABC123def456GHI789"]


def _calls(kind: str, held: HeldSecrets) -> float:
    start = time.perf_counter()
    with holding(held):
        for n in range(500):
            for field in ("title", "release", "error"):
                common.text(kind, field, f"{_TITLES[n % len(_TITLES)]} {n}", max_length=300)
    return time.perf_counter() - start


@pytest.mark.timing
def test_1500_text_calls_with_5_held_values_cost_at_most_1_5_times_main(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    values = [*_HELD, "S3cr3t&P@ss/word+=2024!", "naïve-pässword-9"]
    old: list[float] = []
    new: list[float] = []
    for _ in range(4):  # a held set starts cold, as after a reload; best of four, side by side
        monkeypatch.setattr(common, "_MASKER_KINDS", set())
        old.append(_calls("svc", HeldSecrets(values)))
        monkeypatch.setattr(common, "_MASKER_KINDS", {"svc"})
        new.append(_calls("svc", HeldSecrets(values)))
    assert min(new) <= bound(1.5) * min(old), (old, new)


# --- an ASCII text with a control character in it ---


@pytest.mark.parametrize("control", ["\x01", "\x00", "\x7f"])
def test_a_credential_split_by_an_ascii_control_character_is_masked(control: str) -> None:
    split = KEY[:9] + control + KEY[9:]
    with holding(HeldSecrets([KEY])):
        masked = mask_text(f"bad value {split} here")
    assert masked == "bad value [REDACTED] here"


# --- a masker shared by threads ---


def _in_threads(held: HeldSecrets, value: str, threads: int) -> list[str | None]:
    barrier = threading.Barrier(threads)
    found: list[str | None] = [None] * threads

    def work(index: int) -> None:
        barrier.wait()
        with holding(held):
            found[index] = mask_text(value)

    pool = [threading.Thread(target=work, args=(n,)) for n in range(threads)]
    for thread in pool:
        thread.start()
    for thread in pool:
        thread.join()
    return found


def test_threads_sharing_a_masker_all_give_the_one_answer() -> None:
    """A short value read as a whole word where a fence keeps an emoji selector: the masker's
    lazy state was filled by the first thread in, and a second one in between skipped the form."""
    value = " a\ufe0f1\ufe0fd and a\ufe0f1\ufe0f; a1 "
    with holding(HeldSecrets(["a1"])):
        alone = mask_text(value)
    interval = sys.getswitchinterval()
    sys.setswitchinterval(1e-7)
    try:
        for _ in range(300):
            for answer in _in_threads(HeldSecrets(["a1"]), value, 8):
                assert answer == alone
    finally:
        sys.setswitchinterval(interval)


def test_a_cut_inside_a_marker_moves_back_to_before_it_and_main_shows_the_front_of_it() -> None:
    """The one difference from main with nothing held: where the field's length falls inside a
    marker, main shows its front (``[REDAC``) and the switch cuts before it."""
    value = "x" * 20 + " jane.doe@example.com tail"
    before = "<<untrusted:svc.field>>" + "x" * 20 + " "
    main = _text("svc", value, max_length=27)
    assert main == before + "[REDAC…[truncated]<</>>"
    common.use_masker("svc")
    try:
        assert _text("svc", value, max_length=27) == before + "…[truncated]<</>>"
    finally:
        common._MASKER_KINDS.discard("svc")


# --- the redactor is not run again where it marks what the masker marked ---

_VALUES = ["café-pass", KEY, "naïve-pässword-9", "S3cr3t&P@ss/word+=2024!", "a&b<c>d-key-0000"]


def _written(value: str) -> list[str]:
    return [
        value,
        html.escape(value),
        "".join(f"&#{ord(c)};" if not c.isalnum() else c for c in value),
        urllib.parse.quote(value, safe=""),
        value.replace("-", "&#45;"),
        value.upper(),
    ]


def test_not_running_the_redactor_again_gives_the_output_it_gives(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    lines = [
        template.format(form)
        for value in _VALUES
        for form in _written(value)
        for template in ("bad {} here", "<p>Invalid token {}</p>", "x{}y Bearer abc123!2001:db8::1")
    ]
    lines += [row["text"] for row in _REALISTIC]
    held_for = {
        line: HeldSecrets([*_VALUES, "plex"]) if n % 2 else HeldSecrets(_VALUES)
        for n, line in enumerate(lines)
    }
    skipped = 0
    for line in lines:
        with holding(held_for[line]):
            now = mask_text(line)
            monkeypatch.setattr(masker, "_same_marks", lambda *args: False)
            again = mask_text(line)
            monkeypatch.undo()
        skipped += now != again
        assert now == again, line
    assert skipped == 0


# --- the redactor is run again only where the shortcut does not hold ---


def test_the_redactor_is_run_again_where_it_marks_what_the_masker_does_not_and_only_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []
    real = redact

    def counting(value: str, **kwargs: Any) -> str:
        calls.append(value)
        return real(value, **kwargs)

    monkeypatch.setattr("mcparr.safety.masker.redact", counting)
    with holding(HeldSecrets([KEY, "plex"])):
        # The same marks: the passes are not run again.
        for line in (f"bad {KEY} here", f"a plex and {KEY.upper()}", "title with plex in it"):
            calls.clear()
            mask_text(line)
            assert calls == [], line
        # Nothing found: nothing to compare.
        calls.clear()
        mask_text("a title with nothing held")
        assert calls == []
        # Marks the redactor does not make (a short value in another case, inside a word), or a
        # form f2c9936 did not hold: run again, once.
        for line in ("Plex Media", "the plexus", f"<p>{KEY.replace('-', '&#45;')}</p>"):
            calls.clear()
            mask_text(line)
            assert calls == [line], line


# --- a held set that is not built yet, shared by threads ---


def test_threads_that_share_a_held_set_not_built_yet_build_one_masker(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    built: list[int] = []

    class Slow(masker.Masker):
        def __init__(self, *args: Any, **kwargs: Any) -> None:
            built.append(1)
            time.sleep(0.02)
            super().__init__(*args, **kwargs)

    monkeypatch.setattr(masker, "Masker", Slow)
    held = HeldSecrets([KEY])
    found: list[masker.Masker] = []
    barrier = threading.Barrier(8)

    def work() -> None:
        barrier.wait()
        found.append(held_masker(held))

    pool = [threading.Thread(target=work) for _ in range(8)]
    for thread in pool:
        thread.start()
    for thread in pool:
        thread.join()
    assert sum(built) == 1
    assert len({id(m) for m in found}) == 1


def test_a_text_with_line_breaks_over_the_limit_keeps_them_and_is_cut_by_the_redactor() -> None:
    line = f"worker 7 said bad token {KEY} twice\n"
    text = line * (3 * 262_144 // len(line))
    with holding(HeldSecrets([KEY])):
        masked = mask_text(text, lines=True)
        assert masked == redact(text)
    assert masked is not None
    assert masked.count("\n") > 1000
    assert KEY not in masked
    assert masked.endswith(TRUNCATED)


def test_a_call_that_finds_its_masker_does_not_wait_for_the_lock() -> None:
    held = HeldSecrets([KEY])
    built = held_masker(held)
    got: list[masker.Masker] = []
    with masker._HELD_ONLY_LOCK:
        thread = threading.Thread(target=lambda: got.append(held_masker(held)))
        thread.start()
        thread.join(timeout=5)
        assert not thread.is_alive()
    assert got == [built]


@pytest.mark.parametrize(
    ("value", "now"),
    [
        ("apikey=q&&#104;unter2x(fake\u00adKey0000 end)", "apikey=[REDACTED] end)"),
        ("x password=a&&#104;&#117;nter2x(fake\u00adKey0000)) y", "x password=[REDACTED] y"),
    ],
)
def test_every_pick_is_made_without_the_last_step_with_a_length_limit_too(
    value: str, now: str
) -> None:
    # Made with the step, a pick among the outputs is another one, and the text it gives differs
    # from the one without a limit (#379).
    with holding(HeldSecrets(["hunter2x", "fakeKey0000"])):
        assert mask_text(value) == now
        assert mask_text(value, max_length=1_000) == now
