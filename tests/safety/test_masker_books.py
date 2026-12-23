"""The books and files group on the shared masker (#333, step 3, PR 4), against the migration bar.

ReadMeABook, Calibre-Web, OpenAudible and qbit_manage return their free text through ``text()``
alone, so the switch (``use_masker``) is the whole move. Each test compares with main
(``2871863``), whose output ``masking_corpus_books.py`` snapshotted for 984 realistic cases under
four sets of held values, then runs this checkout under three hash seeds:

1. Nothing held: no case changes. With long keys held, or with also user names held, only the
   kinds in :data:`KINDS` change; the user names add no change to those short passwords make.
2. Each changed case is one of those kinds, decided by a rule written here from the snapshot and
   the held values, not from the masker's output: the new text is main's with only the held value
   replaced, or the cut moved off a marker. Their counts are pinned.
3. No held value shows in any case, in any form the owner listed (made by the tests' own encoder).
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path

import masking_corpus_books as corpus
import masking_coverage
import pytest
from kind_harness import FAKE_KEY, call

from mcparr.kinds import calibreweb, openaudible, qbitmanage, readmeabook
from mcparr.kinds.common import _MASKER_KINDS, text, unfenced
from mcparr.safety.fence import TRUNCATION_MARKER
from mcparr.safety.redact import REDACTED, HeldSecrets, holding, shows_other
from mcparr.service import clean_result
from safety.test_masker import encoded

SNAPSHOT = json.loads(corpus.SNAPSHOT.read_text(encoding="utf-8"))
CASES = [tuple(c) for c in SNAPSHOT["cases"]]
SEEDS = ("0", "7", "random")
SERVICES = ("readmeabook", "calibreweb", "openaudible", "qbitmanage")

# A held credential in a form main did not look for: HTML character references and percent
# encoding (bar 2).
ENCODED = frozenset({"fake&#45;api&#45;key&#45;0000", "fake%2Dapi%2Dkey%2D0000"})
# A held word, which the 4-character rule masks wherever it stands, in any case (bar 2).
_WORD = re.compile("|".join(corpus.WORDS), re.IGNORECASE)
# The cut at 300 characters: main cut through a marker and showed the start of one.
_PARTIAL = re.compile(r"(.*?)\[[REDACT]{0,8}…\[truncated\]", re.DOTALL)
_GLUED = re.compile(r"([A-Za-z][A-Za-z-]*):(?=[^\s/])")
_SHOWN = re.compile(r"([A-Za-z\[\]-]+): (?=\[REDACTED\])")


def _unspaced(shown: str, value: str) -> str:
    """``shown`` without the space after the colon of each header ``value`` writes glued to its
    value (``X-Plex-Token:abc``), and no other."""
    glued = {_WORD.sub(REDACTED, name) for name in _GLUED.findall(value)}
    return _SHOWN.sub(lambda m: m[0] if m[1] not in glued else m[1] + ":", shown)


KIND_ENCODED = "a held key in an encoded form main shows (bar 2)"
KIND_CUT = "the cut no longer ends inside a marker (a cut never splits one)"
KIND_WORD = "a held short password, masked in any case and inside a longer word (4-character rule)"
KIND_SPACE = (
    "the same, in a text with a header with no space after its colon: the space a pass writes "
    "there is let go (AGENTS.md, migration bar 1)"
)
# What each mode changes, as counts of cases by kind. Pinned numbers: a case moving from one kind
# to another, or a new one, fails.
KINDS: dict[str, dict[str, int]] = {
    "nothing": {KIND_CUT: 9},
    "keys": {KIND_ENCODED: 16, KIND_CUT: 16},
    "words": {KIND_ENCODED: 16, KIND_CUT: 16, KIND_WORD: 55, KIND_SPACE: 51},
}
KINDS["names"] = KINDS["words"]


def kind_of(case: tuple[str, ...], main: str | None, now: str | None) -> str | None:
    """Why ``now`` is not ``main``, or None if it is for no reason the definition allows."""
    _, _, value = case
    if main is None or now is None:
        return None
    before, after = unfenced(main), unfenced(now)
    if value in ENCODED and after == REDACTED:
        return KIND_ENCODED
    if (cut := _PARTIAL.fullmatch(before)) is not None and after == cut[1] + TRUNCATION_MARKER:
        return KIND_CUT
    swapped = _WORD.sub(REDACTED, before)
    if after == swapped:
        return KIND_WORD
    if after == _unspaced(swapped, value) and after != swapped:
        return KIND_SPACE
    return None


def changes(mode: str, now: list[str | None]) -> dict[str, int]:
    """The kinds of change in ``now``, with how many cases each; fails on a change of no kind."""
    found: dict[str, int] = {}
    for case, main, new in zip(CASES, SNAPSHOT["returned"][mode], now, strict=True):
        if main == new:
            continue
        kind = kind_of(case, main, new)
        assert kind is not None, (mode, case, main, new)
        found[kind] = found.get(kind, 0) + 1
    return found


@pytest.fixture(scope="module")
def seeded() -> dict[str, dict[str, list[str | None]]]:
    """What a process gives under each hash seed, all run at once."""
    script = str(Path(corpus.__file__))
    runs = {
        seed: subprocess.Popen(
            [sys.executable, script],
            env={**os.environ, "PYTHONHASHSEED": seed},
            stdout=subprocess.PIPE,
            text=True,
        )
        for seed in SEEDS
    }
    out: dict[str, dict[str, list[str | None]]] = {}
    for seed, run in runs.items():
        stdout, _ = run.communicate(timeout=900)
        assert run.returncode == 0, seed
        out[seed] = json.loads(stdout)
    return out


def test_the_snapshot_is_mains_for_this_corpus() -> None:
    assert SNAPSHOT["commit"] == corpus.COMMIT
    assert SNAPSHOT["modes"] == {mode: list(values) for mode, values in corpus.MODES.items()}
    assert SNAPSHOT["user_names"] == list(corpus.USER_NAMES)
    assert corpus.cases() == CASES
    assert len(CASES) == 984  # the CHANGELOG gives this number
    assert set(SNAPSHOT["returned"]) == set(corpus.MODES)


def test_the_corpus_reaches_every_text_each_service_returns() -> None:
    fields = {(s, f) for s, f, _ in CASES}
    assert fields == {
        ("readmeabook", "request.title"),
        ("readmeabook", "request.author"),
        ("calibreweb", "book.title"),
        ("calibreweb", "book.author"),
        ("calibreweb", "ingest.file"),
        ("openaudible", "status.downloading"),
        ("openaudible", "status.converting"),
        ("openaudible", "event.title"),
        ("openaudible", "book.title"),
        ("openaudible", "book.author"),
        ("openaudible", "book.narrator"),
        ("openaudible", "book.series"),
        ("openaudible", "book.series_sequence"),
        ("openaudible", "book.audio_type"),
        ("qbitmanage", "count.label"),
    }
    values = [v for _, _, v in CASES]
    assert any(re.search(r"[A-Za-z]:[^\s]", v) for v in values)  # a header with no space
    assert any(re.search(r"[A-Za-z]: \S", v) for v in values)  # and with one
    assert any("\n" in v for v in values)
    assert any("@" in v for v in values)
    assert any(len(v) > 300 for v in values)


MODULES = (readmeabook, calibreweb, openaudible, qbitmanage)
# Text these services return that goes through neither ``text()`` nor a masker, on main too, and is
# left alone on purpose. No held value leaves through any of them: the service's last check,
# ``McpService._run`` (it looks for held values in the whole result and ``clean_result`` removes
# them, or the result is refused), covers them. Each is a value of a fixed shape, not free text.
LEFT_ALONE = {
    "readmeabook status": "word(): letters, digits, dash, underscore and space, 40 at most",
    "calibreweb formats": "from a regex over the download link: a file extension",
    "openaudible version": "clean_version(): a version number",
    "openaudible connected, license": "letters and spaces, and None where redact() changes it",
    "openaudible event source": "two identifiers, and None where redact() changes them",
}


def test_every_text_call_of_the_services_is_in_the_corpus() -> None:
    assert masking_coverage.uncovered(MODULES, CASES) == set()
    called = {f"{m.KIND}.{f}" for m in MODULES for f in masking_coverage.called_fields(m)}
    assert called == {f"{s}.{f}" for s, f, _ in CASES}


def test_the_paths_left_alone_are_not_text_calls() -> None:
    called = {f"{m.KIND} {f}" for m in MODULES for f in masking_coverage.called_fields(m)}
    assert not called & set(LEFT_ALONE)


def test_the_last_check_covers_a_held_key_in_a_path_left_alone() -> None:
    """A held key in ReadMeABook's ``status``, which no masker reads, is removed by the check
    ``McpService._run`` runs over the whole result, or the result is refused."""
    held = HeldSecrets((FAKE_KEY,))
    request = readmeabook.Request.model_validate(
        {
            "request_id": None,
            "type": None,
            "status": FAKE_KEY,
            "progress": None,
            "title": None,
            "author": None,
            "created": None,
            "updated": None,
            "completed": None,
        }
    )
    result = readmeabook.Requests(
        instance="main",
        total=1,
        returned=1,
        truncated=False,
        requests=[request],
        counts=readmeabook.Counts(
            all=None, active=None, waiting=None, completed=None, failed=None, cancelled=None
        ),
    )
    structured = result.model_dump(mode="json")
    assert held.appears_in(json.dumps(structured))
    cleaned = clean_result(readmeabook.Requests, structured, held)
    assert FAKE_KEY not in json.dumps(cleaned)


def test_each_service_is_on_the_masker() -> None:
    assert set(SERVICES) <= _MASKER_KINDS


def test_a_service_off_the_masker_would_show_a_short_password_in_a_word() -> None:
    """The yardstick for the 4-character rule: the redactor's path, on text the masker hides."""
    with holding(HeldSecrets(("movies",))):
        assert text("kuma", "x", "Moviesaurus") == "<<untrusted:kuma.x>>Moviesaurus<</>>"
        assert (
            text("readmeabook", "x", "Moviesaurus")
            == "<<untrusted:readmeabook.x>>[REDACTED]aurus<</>>"
        )


@pytest.mark.parametrize("seed", SEEDS)
@pytest.mark.parametrize("mode", list(corpus.MODES))
def test_only_the_allowed_kinds_change(
    mode: str, seed: str, seeded: dict[str, dict[str, list[str | None]]]
) -> None:
    assert changes(mode, seeded[seed][mode]) == KINDS[mode]


def test_the_seeds_agree(seeded: dict[str, dict[str, list[str | None]]]) -> None:
    first, *others = seeded.values()
    assert all(other == first for other in others)


def test_nothing_held_changes_only_a_cut_inside_a_marker(
    seeded: dict[str, dict[str, list[str | None]]],
) -> None:
    """The one change allowed with nothing held: a text whose header value the redactor hides, with
    the length limit inside the marker, which no longer ends in half of one."""
    changed = {
        v
        for (_, _, v), a, b in zip(
            CASES, SNAPSHOT["returned"]["nothing"], seeded["0"]["nothing"], strict=True
        )
        if a != b
    }
    assert changed == {"word " * 56 + "Authorization: Bearer fake-token-0000"}


def test_held_user_names_are_masked_as_main_masked_them() -> None:
    """The names mode changes main's own output (it hides the user names), and the move adds to
    that only the kinds of ``KINDS["names"]``, the same as for the short passwords."""
    main = SNAPSHOT["returned"]
    assert sum(a != b for a, b in zip(main["names"], main["words"], strict=True)) > 40


def test_the_cases_with_user_names_are_in_the_corpus() -> None:
    values = " ".join(v for _, _, v in CASES)
    for name in corpus.USER_NAMES:
        assert re.search(rf"\b{name}\b", values, re.IGNORECASE), name


@pytest.mark.parametrize("mode", ["keys", "words", "names"])
def test_no_held_value_shows_in_any_form(
    mode: str, seeded: dict[str, dict[str, list[str | None]]]
) -> None:
    """Bar 2: for each key held (and each short password, in any case), no form of it is in any
    result, whole or inside a longer word; a form with a space or a dash in it is a form too."""
    held = [v for v in corpus.MODES[mode] if v not in corpus.USER_NAMES]
    for case, now in zip(CASES, seeded["0"][mode], strict=True):
        shown = unfenced(now)
        for value in held:
            for form in encoded(value):
                assert form not in shown, (mode, case, value, form)
        # The hiding itself keeps no case of a held word: the text is read in lower case.
        assert not any(w in shown.lower() for w in corpus.WORDS if w in held), (mode, case)


@pytest.mark.parametrize("mode", ["keys", "words", "names"])
def test_each_change_masks_more_and_never_less(
    mode: str, seeded: dict[str, dict[str, list[str | None]]]
) -> None:
    """The yardstick the Kuma and qBittorrent moves used: what a result shows that main's did
    not show."""
    for main, now in zip(SNAPSHOT["returned"][mode], seeded["0"][mode], strict=True):
        if main != now:
            assert not shows_other(unfenced(now), unfenced(main)), (main, now)


EXAMPLES = [
    # (service, field, text, mode, what the service returns)
    (
        "readmeabook",
        "request.title",
        "Plexiglass Dreams",
        "words",
        "<<untrusted:readmeabook.request.title>>[REDACTED]iglass Dreams<</>>",
    ),
    (
        "calibreweb",
        "book.author",
        "Movies",
        "words",
        "<<untrusted:calibreweb.book.author>>[REDACTED]<</>>",
    ),
    (
        "calibreweb",
        "ingest.file",
        "fake%2Dapi%2Dkey%2D0000",
        "keys",
        "<<untrusted:calibreweb.ingest.file>>[REDACTED]<</>>",
    ),
    (
        "openaudible",
        "event.title",
        "fake&#45;api&#45;key&#45;0000",
        "keys",
        "<<untrusted:openaudible.event.title>>[REDACTED]<</>>",
    ),
    (
        "qbitmanage",
        "count.label",
        "Plex Media Server on nas.example.net: X-Plex-Token:abc123",
        "words",
        "<<untrusted:qbitmanage.count.label>>"
        "[REDACTED] Media Server on nas.example.net: X-[REDACTED]-Token:[REDACTED]<</>>",
    ),
    (
        "qbitmanage",
        "count.label",
        "X-Plex-Token:abc123abc123abc123ab",
        "keys",
        "<<untrusted:qbitmanage.count.label>>X-Plex-Token: [REDACTED]<</>>",
    ),
    (
        "openaudible",
        "book.title",
        "Cookie:SID=fake-session-0000 retried with fake-password-0000",
        "words",
        "<<untrusted:openaudible.book.title>>Cookie: [REDACTED]<</>>",
    ),
]


@pytest.mark.parametrize(("service", "field", "value", "mode", "expected"), EXAMPLES)
def test_example_rows(
    service: str,
    field: str,
    value: str,
    mode: str,
    expected: str,
    seeded: dict[str, dict[str, list[str | None]]],
) -> None:
    index = CASES.index((service, field, value))
    assert seeded["0"][mode][index] == expected


# --- the tools themselves: the switch reaches each tool's text, not only the functions above ------

ENCODED_KEY = "fake%2Dapi%2Dkey%2D0000"
SHOWN = "<<untrusted:{}>>[REDACTED] one<</>>"


@pytest.mark.anyio
async def test_each_tool_masks_a_held_key_in_a_form_main_showed(tmp_path: Path) -> None:
    """Through ``call`` (the real guarded client and the real tool function), with the key held
    and written percent-encoded in each text the group's tools return."""
    import json as jsonlib

    from mcparr.kinds.calibreweb import CALIBREWEB
    from mcparr.kinds.openaudible import OPENAUDIBLE
    from mcparr.kinds.qbitmanage import QBITMANAGE
    from mcparr.kinds.readmeabook import READMEABOOK

    written = f"{ENCODED_KEY} one"
    with holding(HeldSecrets((FAKE_KEY,))):
        found, _ = await call(
            READMEABOOK,
            "readmeabook_requests",
            {"/api/requests": {"requests": [{"audiobook": {"title": written, "author": written}}]}},
        )
        assert [(r.title, r.author) for r in found.requests] == [  # type: ignore[attr-defined]
            (SHOWN.format("readmeabook.request.title"), SHOWN.format("readmeabook.request.author"))
        ]
        folder = tmp_path / "ingest"
        folder.mkdir()
        (folder / f"{ENCODED_KEY}.epub").write_bytes(b"x")
        listed, _ = await call(CALIBREWEB, "calibreweb_ingest", {}, files=[folder])
        assert [f.name for f in listed.files] == [  # type: ignore[attr-defined]
            "<<untrusted:calibreweb.ingest.file>>[REDACTED].epub<</>>"
        ]
        log = tmp_path / "qbit_manage.log"
        log.write_text(
            "\n".join(
                f"[2026-12-16 09:30:12,123] [qbit_manage.py:580] [INFO] | {m} |"
                for m in ("Finished Run", f"Total {written}: 3", "Run Time: 0:00:12")
            )
        )
        last, _ = await call(QBITMANAGE, "qbitmanage_last_run", {}, files=[log])
        assert [c.label for c in last.counts] == [  # type: ignore[attr-defined]
            SHOWN.format("qbitmanage.count.label")
        ]
        status = tmp_path / "status.json"
        status.write_text(jsonlib.dumps({"status": {"Downloading": written}}))
        audible_log = tmp_path / "log.txt"
        audible_log.write_text("<log>\n</log>\n")
        options = {"status_file": str(status), "log_file": str(audible_log)}
        audible, _ = await call(
            OPENAUDIBLE,
            "openaudible_status",
            {},
            files=[status, audible_log],
            options=options,
        )
        assert audible.status.downloading == SHOWN.format(  # type: ignore[attr-defined]
            "openaudible.status.downloading"
        )
