# ruff: noqa: E501  (the table holds texts as the apps write them, one row each)
"""Plex, Tautulli, Seerr, Maintainerr and Kometa on the shared masker (#333, step 3, PR 4).

1. Realistic text is as main (``2871863``) gave it: ``masking_corpus_media`` holds 774 texts a
   tool of these services passes to ``text()``, under four sets of held values and three hash
   seeds. Each text that now reads otherwise is in a table below with what it reads and why, and
   every difference hides more than main did. The kinds of difference are the ones the working
   definition on #333 allows: a held credential in an encoding or a case main misses, and one of 4
   to 7 characters inside a longer word.
2. A held credential in each encoding the owner pinned (bar 2) is not left showing in any of the
   services' fields.
3. Each tool of the group returns the masked text from a fixture.

A value held only as a user name keeps main's matching: no text changes for one.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import masking_corpus_media as corpus
import masking_coverage
import pytest
from kind_harness import FAKE_KEY, call, dumped

from mcparr.kinds import kometa, maintainerr, plex, radarr, seerr, sonarr, tautulli
from mcparr.kinds.common import text, unfenced, word
from mcparr.safety.fence import TRUNCATION_MARKER
from mcparr.safety.masker import MARKERS
from mcparr.safety.redact import HeldSecrets, holding
from mcparr.safety.shown import fixed
from mcparr.service import clean_result
from safety.test_masker import encoded

SNAPSHOT = json.loads(corpus.SNAPSHOT.read_text(encoding="utf-8"))
SEEDS = ("0", "42", "random")
SERVICES = ("plex", "tautulli", "seerr", "maintainerr", "kometa")
# Seerr's titles are Sonarr's and Radarr's: ``text(kind, "title", ...)`` with the library's kind.
# Those two kinds move to the masker in the arr group's branch (#333, PR 5), which merges before
# this one. So each test below passes whether or not that branch is in: a text of these kinds is
# main's output while the kind is not on the masker, and the table's output once it is.
ARR = (sonarr.KIND, radarr.KIND)
pytestmark = pytest.mark.anyio

CASE = (
    "a held credential of 4 to 7 characters in another case than it is held in: main matches it "
    "as written only, the masker in any case (bar 2, case changes)"
)
INSIDE = (
    "a held credential of 4 to 7 characters inside a longer word: main matches it as a whole word "
    "only (bar 2, the owner's decision on the first review of #349)"
)
ENCODED = "a held credential percent-encoded, which main does not look for (bar 2)"
SPACE = (
    "no space after a header's colon, which the masker lets go where a text does not fall back "
    "(#333, PR 3), beside a difference of another kind in the same text"
)
MARKER = "the text holds a marker of its own, so the whole text is masked (#333, PR 3)"
CUT = (
    "the length limit falls inside a marker: main showed the start of it (`[REDA`), the cut now "
    "moves back to before it (#333, PR 3); the one change allowed with nothing held"
)
type Table = dict[str, tuple[str, tuple[str, ...]]]

# Each text a tool passes to ``text()`` that now reads otherwise than main, under each set of held
# values: what it reads (inside the fence), and why. A text main shows and the masker hides is
# here, and one both hide differently; none shows more.
NOTHING: Table = {
    "word " * 56 + "Authorization: Bearer fake-token-0000": (
        "word " * 56 + "Authorization: " + TRUNCATION_MARKER,
        (CUT,),
    ),
}
KEYS: Table = {
    "word " * 56 + "Authorization: Bearer fake-token-0000": (
        "word " * 56 + "Authorization: " + TRUNCATION_MARKER,
        (CUT,),
    ),
    "Title fake%2Dtautulli%2Dkey%2D0000 encoded": ("Title [REDACTED] encoded", (ENCODED,)),
    "Plex Error: fake%2Dpassword%2D0000 refused": ("Plex Error: [REDACTED] refused", (ENCODED,)),
}
SHORT: Table = {
    "word " * 56 + "Authorization: Bearer fake-token-0000": (
        "word " * 56 + "Authorization: " + TRUNCATION_MARKER,
        (CUT,),
    ),
    "Movies: The Movie": ("[REDACTED]: The Movie", (CASE,)),
    "The Plex Files": ("The [REDACTED] Files", (CASE,)),
    "Plex Media Server: A History": ("[REDACTED] Media Server: A History", (CASE,)),
    "Best Movies of 2020": ("Best [REDACTED] of 2020", (CASE,)),
    "Movies": ("[REDACTED]", (CASE,)),
    "Plex Movies": ("[REDACTED] [REDACTED]", (CASE,)),
    "Title fake%2Dtautulli%2Dkey%2D0000 encoded": ("Title [REDACTED] encoded", (ENCODED,)),
    "Title X-Plex-Token=fakePlexToken0000abcd in it": (
        "Title X-[REDACTED]-Token=[REDACTED] in it",
        (CASE,),
    ),
    "Title X-Plex-Token:fakePlexToken0000abcd": (
        "Title X-[REDACTED]-Token:[REDACTED]",
        (CASE, SPACE),
    ),
    "Title X-Plex-Token: fakePlexToken0000abcd": ("Title X-[REDACTED]-Token: [REDACTED]", (CASE,)),
    "Title in D:\\Media\\Movies\\Example Film": (
        "Title in D:\\Media\\[REDACTED]\\Example Film",
        (CASE,),
    ),
    "Anime Movies": ("Anime [REDACTED]", (CASE,)),
    "4K Movies": ("4K [REDACTED]", (CASE,)),
    "Kids Movies": ("Kids [REDACTED]", (CASE,)),
    "Plex": ("[REDACTED]", (CASE,)),
    "Movies (NAS)": ("[REDACTED] (NAS)", (CASE,)),
    "Movies - nas.example.net": ("[REDACTED] - nas.example.net", (CASE,)),
    "/mnt/nas/Movies": ("/mnt/nas/[REDACTED]", (CASE,)),
    "D:\\Media\\Movies": ("D:\\Media\\[REDACTED]", (CASE,)),
    "Movies fake-password-0000": ("[REDACTED] [REDACTED]", (CASE,)),
    "Movies on 192.0.2.10": ("[REDACTED] on [REDACTED-IP]", (CASE,)),
    "Plex Admin": ("[REDACTED] Admin", (CASE,)),
    "Plex Web": ("[REDACTED] Web", (CASE,)),
    "Plex for Roku": ("[REDACTED] for Roku", (CASE,)),
    "Plex for Android (TV)": ("[REDACTED] for Android (TV)", (CASE,)),
    "Plex for iOS": ("[REDACTED] for iOS", (CASE,)),
    "Plex HTPC": ("[REDACTED] HTPC", (CASE,)),
    "Plexamp": ("[REDACTED]amp", (CASE, INSIDE)),
    "Plex for LG": ("[REDACTED] for LG", (CASE,)),
    "Plex for Xbox": ("[REDACTED] for Xbox", (CASE,)),
    "Plex for Roku 192.0.2.50": ("[REDACTED] for Roku [REDACTED-IP]", (CASE,)),
    "Plex Media Player on desk.example.net": (
        "[REDACTED] Media Player on desk.example.net",
        (CASE,),
    ),
    "Plex for fakePlexToken0000abcd": ("[REDACTED] for [REDACTED]", (CASE,)),
    "plexuser": ("[REDACTED]user", (INSIDE,)),
    "Leaving soon: Movies": ("Leaving soon: [REDACTED]", (CASE,)),
    "Movies not watched since 2020": ("[REDACTED] not watched since 2020", (CASE,)),
    "Plex Error: no items found": ("[REDACTED] Error: no items found", (CASE,)),
    "Plex Error: 401 Unauthorized: http://192.0.2.10:32400/library/sections?X-Plex-Token=fakePlexToken0000abcd": (
        "[REDACTED] Error: 401 Unauthorized: http://[REDACTED-IP]:32400/library/sections?X-[REDACTED]-Token=[REDACTED]",
        (CASE,),
    ),
    "Plex Media Server on nas.example.net: X-Plex-Token:abc123": (
        "[REDACTED] Media Server on nas.example.net: X-[REDACTED]-Token:[REDACTED]",
        (CASE, SPACE),
    ),
    "Plex Media Server on nas.example.net: X-Plex-Token: abc123": (
        "[REDACTED] Media Server on nas.example.net: X-[REDACTED]-Token: [REDACTED]",
        (CASE,),
    ),
    "Plex Error: request headers X-Plex-Token:fakePlexToken0000abcd X-Plex-Client-Identifier:c0ffee": (
        "[REDACTED] Error: request headers X-[REDACTED]-Token:[REDACTED]",
        (CASE, SPACE),
    ),
    "Plex Error: request headers X-Plex-Token: fakePlexToken0000abcd Accept: application/json": (
        "[REDACTED] Error: request headers X-[REDACTED]-Token: [REDACTED]",
        (CASE,),
    ),
    "Plex Error: Collection Movies not found in library Movies": (
        "[REDACTED] Error: Collection [REDACTED] not found in library [REDACTED]",
        (CASE,),
    ),
    "Convert Warning: D:\\Media\\Movies\\Example Film not found": (
        "Convert Warning: D:\\Media\\[REDACTED]\\Example Film not found",
        (CASE,),
    ),
    "Plex Error: Playlist admin not found for user alice": (
        "[REDACTED] Error: Playlist admin not found for user alice",
        (CASE,),
    ),
    "Plex Error: user dashboard has no access to library Movies": (
        "[REDACTED] Error: user dashboard has no access to library [REDACTED]",
        (CASE,),
    ),
    "Plex Error: could not log in as admin with password fake-password-0000": (
        "[REDACTED] Error: could not log in as admin with password [REDACTED]",
        (CASE,),
    ),
    "Plex Error: could not log in as admin@example.com": (
        "[REDACTED] Error: could not log in as [REDACTED-EMAIL]",
        (CASE,),
    ),
    "Metadata Error: Plex Error: Movie Example Film: invalid poster at https://example.com/p.jpg?token=fake-token-0000": (
        "Metadata Error: [REDACTED] Error: Movie Example Film: invalid poster at https://example.com/p.jpg?token=[REDACTED]",
        (CASE,),
    ),
    "Plex Error: [REDACTED] in the settings": ("[REDACTED]", (MARKER,)),
    "Plex Error: FAKEPLEXTOKEN0000ABCD refused": ("[REDACTED] Error: [REDACTED] refused", (CASE,)),
    "Plex Error: fake%2Dpassword%2D0000 refused": (
        "[REDACTED] Error: [REDACTED] refused",
        (ENCODED, CASE),
    ),
    "Plex Error: movies library is empty": (
        "[REDACTED] Error: [REDACTED] library is empty",
        (CASE,),
    ),
    "Plex Error: Plex URL is probably invalid": (
        "[REDACTED] Error: [REDACTED] URL is probably invalid",
        (CASE,),
    ),
    "Plex Error: Plex token is invalid": ("[REDACTED] Error: [REDACTED] token is invalid", (CASE,)),
    "Plex Error: Plex connection attempt returned 'Unauthorized'": (
        "[REDACTED] Error: [REDACTED] connection attempt returned 'Unauthorized'",
        (CASE,),
    ),
    "Plex Error: Plex did not respond within the 60-second timeout.": (
        "[REDACTED] Error: [REDACTED] did not respond within the 60-second timeout.",
        (CASE,),
    ),
    "Plex Error: Plex Token is read only. Please get a new token": (
        "[REDACTED] Error: [REDACTED] Token is read only. Please get a new token",
        (CASE,),
    ),
    "Plex Error: Unable to reach plex.tv to sync playlist for user alice: HTTPSConnectionPool(host='plex.tv', port=443): Max retries exceeded with url: /api/v2/user": (
        "[REDACTED] Error: Unable to reach [REDACTED].tv to sync playlist for user alice: HTTPSConnectionPool(host='[REDACTED].tv', port=443): Max retries exceeded with url: /api/v2/user",
        (CASE,),
    ),
    "Plex Error: HTTPConnectionPool(redacted): Max retries exceeded with url: /library/sections?X-Plex-Token=(redacted) (Caused by NewConnectionError)": (
        "[REDACTED] Error: HTTPConnectionPool(redacted): Max retries exceeded with url: /library/sections?X-[REDACTED]-Token=[REDACTED] (Caused by NewConnectionError)",
        (CASE,),
    ),
    "Plex Error: Plex URL is probably invalid: http://192.0.2.10:32400/?X-Plex-Token=fakePlexToken0000abcd": (
        "[REDACTED] Error: [REDACTED] URL is probably invalid: http://[REDACTED-IP]:32400/?X-[REDACTED]-Token=[REDACTED]",
        (CASE,),
    ),
    "Plex Error: Plex Library 'plex' not found. Options: TV Shows, Movies": (
        "[REDACTED] Error: [REDACTED] Library '[REDACTED]' not found. Options: TV Shows, [REDACTED]",
        (CASE,),
    ),
    "Plex Error: Plex Library 'Movies' not found. Options: TV Shows, Movies": (
        "[REDACTED] Error: [REDACTED] Library '[REDACTED]' not found. Options: TV Shows, [REDACTED]",
        (CASE,),
    ),
    "Plex Error: " + "x" * 400: ("[REDACTED] Error: " + "x" * 282 + TRUNCATION_MARKER, (CASE,)),
}
USERS: Table = {
    "word " * 56 + "Authorization: Bearer fake-token-0000": (
        "word " * 56 + "Authorization: " + TRUNCATION_MARKER,
        (CUT,),
    ),
    "Movies: The Movie": ("[REDACTED]: The Movie", (CASE,)),
    "Best Movies of 2020": ("Best [REDACTED] of 2020", (CASE,)),
    "Movies": ("[REDACTED]", (CASE,)),
    "Plex Movies": ("Plex [REDACTED]", (CASE,)),
    "Title fake%2Dtautulli%2Dkey%2D0000 encoded": ("Title [REDACTED] encoded", (ENCODED,)),
    "Title in D:\\Media\\Movies\\Example Film": (
        "Title in D:\\Media\\[REDACTED]\\Example Film",
        (CASE,),
    ),
    "Anime Movies": ("Anime [REDACTED]", (CASE,)),
    "4K Movies": ("4K [REDACTED]", (CASE,)),
    "Kids Movies": ("Kids [REDACTED]", (CASE,)),
    "Movies (NAS)": ("[REDACTED] (NAS)", (CASE,)),
    "Movies - nas.example.net": ("[REDACTED] - nas.example.net", (CASE,)),
    "/mnt/nas/Movies": ("/mnt/nas/[REDACTED]", (CASE,)),
    "D:\\Media\\Movies": ("D:\\Media\\[REDACTED]", (CASE,)),
    "Movies fake-password-0000": ("[REDACTED] [REDACTED]", (CASE,)),
    "Movies on 192.0.2.10": ("[REDACTED] on [REDACTED-IP]", (CASE,)),
    "Leaving soon: Movies": ("Leaving soon: [REDACTED]", (CASE,)),
    "Movies not watched since 2020": ("[REDACTED] not watched since 2020", (CASE,)),
    "Plex Error: Collection Movies not found in library Movies": (
        "Plex Error: Collection [REDACTED] not found in library [REDACTED]",
        (CASE,),
    ),
    "Convert Warning: D:\\Media\\Movies\\Example Film not found": (
        "Convert Warning: D:\\Media\\[REDACTED]\\Example Film not found",
        (CASE,),
    ),
    "Plex Error: user dashboard has no access to library Movies": (
        "Plex Error: user [REDACTED] has no access to library [REDACTED]",
        (CASE,),
    ),
    "Plex Error: fake%2Dpassword%2D0000 refused": ("Plex Error: [REDACTED] refused", (ENCODED,)),
    "Plex Error: Plex Library 'plex' not found. Options: TV Shows, Movies": (
        "Plex Error: Plex Library '[REDACTED]' not found. Options: TV Shows, [REDACTED]",
        (CASE,),
    ),
    "Plex Error: Plex Library 'Movies' not found. Options: TV Shows, Movies": (
        "Plex Error: Plex Library '[REDACTED]' not found. Options: TV Shows, [REDACTED]",
        (CASE,),
    ),
}

TABLES: dict[str, Table] = {"nothing": NOTHING, "keys": KEYS, "short": SHORT, "users": USERS}
# How many of the corpus's lines (an entry is one field's text) differ from main, per set.
ARR_CHANGED = {"nothing": 0, "keys": 2, "short": 20, "users": 10}  # both kinds together
CHANGED = {"nothing": 1, "keys": 8, "short": 188, "users": 78}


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
        stdout, _ = run.communicate(timeout=600)
        assert run.returncode == 0, seed
        out[seed] = json.loads(stdout)
    return out


def _open(fenced: str | None) -> str:
    match = re.match(r"<<untrusted:[a-z0-9_.]*>>", fenced or "")
    assert match is not None
    return match.group()


def _expected(scenario: str) -> list[str | None]:
    """Main's output for the corpus, with each difference of the table applied."""
    table = TABLES[scenario]
    found: list[str | None] = []
    for (_service, _, _, written), main in zip(
        SNAPSHOT["entries"], SNAPSHOT["outputs"][scenario], strict=True
    ):
        if written in table and main is not None:
            found.append(_open(main) + table[written][0] + "<</>>")
        else:
            found.append(main)
    return found


def test_the_snapshot_is_main_s() -> None:
    assert SNAPSHOT["commit"] == corpus.COMMIT
    assert SNAPSHOT["entries"] == [list(e) for e in corpus.entries()]
    assert SNAPSHOT["scenarios"] == {
        k: [list(v[0]), list(v[1])] for k, v in corpus.SCENARIOS.items()
    }
    assert len(SNAPSHOT["entries"]) == 774
    assert {e[0] for e in SNAPSHOT["entries"]} == {*SERVICES, *ARR}


@pytest.mark.parametrize("scenario", list(TABLES))
def test_realistic_text_is_as_main_gave_it_but_for_the_table(
    seeded: dict[str, dict[str, list[str | None]]], scenario: str
) -> None:
    expected = _expected(scenario)
    for seed, got in seeded.items():
        assert got[scenario] == expected, seed


@pytest.mark.parametrize("scenario", list(TABLES))
def test_each_row_of_the_table_is_used_and_the_changes_are_counted(
    seeded: dict[str, dict[str, list[str | None]]], scenario: str
) -> None:
    got = seeded["0"][scenario]
    main = SNAPSHOT["outputs"][scenario]
    rows = list(zip(SNAPSHOT["entries"], main, got, strict=True))
    changed = [e[3] for e, a, b in rows if a != b and e[0] not in ARR]
    assert len(changed) == CHANGED[scenario]
    # A title of the arr kinds differs from main only once its kind is on the masker.
    arr = [e[3] for e, a, b in rows if a != b and e[0] in ARR]
    assert len(arr) == ARR_CHANGED[scenario]
    assert set(changed) | set(arr) <= set(TABLES[scenario])
    assert set(changed) | set(arr) == set(TABLES[scenario])


def test_the_table_lists_the_kinds_and_each_row_has_one() -> None:
    kinds = {CASE, INSIDE, ENCODED, SPACE, MARKER, CUT}
    rows = [row for table in TABLES.values() for row in table.values()]
    assert all(row[1] and set(row[1]) <= kinds for row in rows)
    assert {k for row in rows for k in row[1]} == kinds


def _held_values() -> tuple[str, ...]:
    return (*corpus.KEYS, *corpus.SHORT_PASSWORDS)


def _is_true_of(kind: str, written: str, shown: str) -> bool:
    """Whether the kind of difference is what ``written`` and ``shown`` show: a necessary
    condition, so a row given the wrong kind fails (a test of the kinds' names alone would not)."""
    held = _held_values()
    if kind == CASE:
        return any(
            m.group() != value
            for value in held
            for m in re.finditer(re.escape(value), written, re.IGNORECASE)
        )
    if kind == INSIDE:
        return any(
            re.search(rf"\w{re.escape(v)}|{re.escape(v)}\w", written, re.IGNORECASE)
            for v in held
            if 4 <= len(v) <= 7
        )
    if kind == ENCODED:
        return "%" in written
    if kind == SPACE:
        return re.search(r"[A-Za-z]:[^\s/\\]", written) is not None
    if kind == MARKER:
        return any(marker in written for marker in MARKERS)
    return shown.endswith(TRUNCATION_MARKER)  # CUT


def test_each_kind_of_a_row_is_true_of_the_row() -> None:
    for table in TABLES.values():
        for written, (shown, kinds) in table.items():
            for kind in kinds:
                assert _is_true_of(kind, written, shown), (kind, written)


_LITERAL = re.compile(r"\[REDACTED(?:-[A-Z]+)?\]")


def _is_subsequence(small: str, big: str) -> bool:
    chars = iter(big)
    return all(c in chars for c in small)


@pytest.mark.parametrize("scenario", ["keys", "short", "users"])
def test_every_difference_hides_what_main_hid(
    seeded: dict[str, dict[str, list[str | None]]], scenario: str
) -> None:
    got = seeded["0"][scenario]
    for entry, main, now in zip(
        SNAPSHOT["entries"], SNAPSHOT["outputs"][scenario], got, strict=True
    ):
        if main != now:
            before = _LITERAL.sub("", unfenced(main))
            after = _LITERAL.sub("", unfenced(now))
            assert _is_subsequence(after, before), (main, now)
            if TABLES[scenario][entry[3]][1] == (CUT,):
                continue  # the cut moved off half a marker: nothing more is hidden
            assert len(_LITERAL.findall(unfenced(now))) >= len(_LITERAL.findall(unfenced(main)))
            assert "[REDACTED" in unfenced(now)


def test_nothing_held_changes_only_a_cut_inside_a_marker(
    seeded: dict[str, dict[str, list[str | None]]],
) -> None:
    """The one change allowed with nothing held: a header value the redactor hides, with the
    length limit inside the marker, which no longer ends in the start of one."""
    changed = {
        e[3]
        for e, a, b in zip(
            SNAPSHOT["entries"], SNAPSHOT["outputs"]["nothing"], seeded["0"]["nothing"], strict=True
        )
        if a != b
    }
    assert changed == {corpus._CUT_IN_A_MARKER}
    assert set(TABLES["nothing"]) == changed
    assert {k for _, kinds in TABLES["nothing"].values() for k in kinds} == {CUT}


def test_a_user_name_keeps_main_s_matching() -> None:
    # No text that holds a value held only as a user name changes for it: ``admin`` and ``alice``
    # are masked as written, as whole words if short, and not in another case (the decision on
    # #349).
    users = SNAPSHOT["outputs"]["users"]
    expected = _expected("users")
    checked = 0
    for (_, _, _, written), main, now in zip(SNAPSHOT["entries"], users, expected, strict=True):
        if re.search(r"admin|alice|dashboard", written, re.IGNORECASE) and "Movies" not in written:
            assert now == main, written
            checked += 1
    assert checked > 40


MODULES = (plex, tautulli, seerr, maintainerr, kometa)
# The check reads a call's field and counts it as the module's: Seerr's titles are held as
# Sonarr's and Radarr's, the kinds the call passes, and count here as Seerr's.
CASES = [("seerr" if e[0] in ARR else e[0], e[1], e[3]) for e in SNAPSHOT["entries"]]
# A device's name, a field added after the snapshot was made (#535): hidden by default, and its
# masking is tested in tests/test_masking_devices.py, where it is declared and numbered.
CASES += [
    ("plex", "session.device", "Example's Living Room TV"),
    ("tautulli", "session.device", "Example's Living Room TV"),
    ("tautulli", "play.device", "Example's Living Room TV"),
]
# Text these services return that goes through neither ``text()`` nor ``message()``, on main too,
# and is left alone on purpose. Each is a value of a fixed shape, not free text, and the service's
# last check, ``McpService._run`` (it looks for held values in the whole result and
# ``clean_result`` removes them, or the result is refused), covers a held value in any of them.
_WORD = "word(): letters, digits, dash, underscore and space"
LEFT_ALONE = {
    "plex type, subtype, scanner, language, container, video_codec, video_resolution": _WORD,
    "plex state, location": _WORD + ", 20 or 10 at most",
    "plex agent": "a pattern: letters, digits, dot, underscore and dash",
    "plex guid": "a pattern: a scheme, then letters, digits and . _ ~ / : ? = & % -",
    "plex version": "clean_version(): a version number",
    "tautulli media_type, state, transcode_decision, video_resolution, location, type": _WORD,
    "tautulli quality_profile": "a pattern: letters, digits, dot and space, 40 at most",
    "tautulli version": "clean_version(): a version number",
    "maintainerr library_id, media_server_id": _WORD + ", 64 at most",
    "maintainerr version": "clean_version(): a version number",
    "kometa version, newest_version": "clean_version(): a version number",
}


def test_every_text_call_of_the_services_is_in_the_corpus() -> None:
    """Seerr's titles call ``text(kind, "title", ...)`` with Sonarr's or Radarr's name as the
    service, which the check can't read: it reads the field, and counts it as Seerr's, whose
    settings will cover it in step 4. The corpus holds them as ``sonarr`` and ``radarr``."""
    assert masking_coverage.uncovered(MODULES, CASES) == set()
    called = {f"{m.KIND}.{f}" for m in MODULES for f in masking_coverage.called_fields(m)}
    assert called == {f"{s}.{f}" for s, f, _ in CASES}
    assert "seerr.title" in called


def test_the_paths_left_alone_are_not_text_calls() -> None:
    called = {f"{m.KIND} {f}" for m in MODULES for f in masking_coverage.called_fields(m)}
    assert not called & set(LEFT_ALONE)
    assert not {f for k in LEFT_ALONE for f in k.split(" ", 1)[1].split(", ")} & {
        f.split(".")[-1] for m in MODULES for f in masking_coverage.called_fields(m)
    }


def test_the_last_check_covers_a_held_key_in_a_path_left_alone() -> None:
    """A held key in a ``word()`` field no masker reads is removed by the check
    ``McpService._run`` runs over the whole result."""
    held = HeldSecrets((corpus.TAUTULLI_KEY,))
    session = plex.Session.model_validate(
        {
            "user": None,
            "person": None,
            "device": None,
            "item": {
                "rating_key": None,
                "type": corpus.TAUTULLI_KEY,
                "title": None,
                "show": None,
                "season": None,
                "episode": None,
                "year": None,
                "library": None,
                "added": None,
            },
            "state": corpus.TAUTULLI_KEY,
            "progress_percent": None,
            "transcoding": False,
            "product": None,
            "platform": None,
            "location": None,
            "bandwidth_kbps": None,
            "live": None,
        }
    )
    result = plex.Sessions(
        instance="main",
        count=1,
        live_count=0,
        live_unknown=1,
        sessions=[session],
        more_sessions=False,
    )
    structured = result.model_dump(mode="json")
    assert held.appears_in(json.dumps(structured))
    assert corpus.TAUTULLI_KEY not in json.dumps(clean_result(plex.Sessions, structured, held))


def test_a_path_left_alone_holds_an_address_only_where_the_setting_shows_one() -> None:
    """The gap #333 reported, closed by step 4b: the last check removes what MCParr holds, and no
    masker reads these fields, so a pattern that allows dots let an IPv4 address through
    (Tautulli's quality profile, Plex's agent and guid). They follow the ``address`` setting now
    (tests/test_masking_apply.py). ``word()`` still takes a login or host name written with
    dashes, which has no shape to find."""
    assert tautulli._profile("192.0.2.5") is None
    assert plex._agent("192.0.2.5") is None
    # The match is read from the guid as Plex wrote it, and what is shown is ``fixed()`` of it.
    assert fixed(plex._guid("plex://192.0.2.5/x")) is None
    assert tautulli._profile("1.5 Mbps 480p") == "1.5 Mbps 480p"
    assert word("nas-example-net") == "nas-example-net"


# --- bar 2: a held credential in each encoding ----------------------------------------------------

FILLER = " "
FIELDS = {
    "plex": ("item.title", "session.user", "library.title"),
    "tautulli": (
        "session.title",
        "play.user",
        "library.name",
        "session.channel",
        "session.channel_call_sign",
    ),
    "seerr": ("request.requester",),
    "maintainerr": ("collection.title",),
    "kometa": ("problem.message",),
}


def _left(fenced: str | None) -> str:
    shown = unfenced(fenced).removesuffix(TRUNCATION_MARKER)
    for marker in MARKERS:
        shown = shown.replace(marker, "")
    return shown.replace(FILLER, "")


@pytest.mark.parametrize("value", corpus.KEYS)
def test_no_encoding_of_a_held_credential_stays_in_any_field(value: str) -> None:
    forms = encoded(value)
    assert len(forms) > 20
    with holding(corpus._held(corpus.KEYS)):
        for service, fields in FIELDS.items():
            for field in fields:
                for form in forms:
                    for written in (form, f"a{FILLER}{form}{FILLER}b", f"Token:{form}"):
                        left = _left(text(service, field, written))
                        assert left in ("", "ab", "Token:"), (service, field, written, left)


# --- the tools: each returns masked text from a fixture -------------------------------------------


def _swapped(fixture: object, old: str, new: str) -> Any:
    return json.loads(json.dumps(fixture).replace(old, new))


async def test_plex_sessions_mask_a_held_name_and_a_short_password() -> None:
    from test_kind_plex import SESSIONS, answers

    from mcparr.kinds import plex as px
    from mcparr.kinds.plex import PLEX

    swapped = _swapped(SESSIONS, "Example Viewer", corpus.PLEX_TOKEN)
    with holding(corpus._held((*corpus.KEYS, "plex"))):
        output, _ = await call(PLEX, "plex_sessions", answers(**{"/status/sessions": swapped}))
    assert isinstance(output, px.Sessions)
    playing, _ = output.sessions
    assert playing.user == "<<untrusted:plex.session.user>>[REDACTED]<</>>"
    assert playing.product == "<<untrusted:plex.session.product>>[REDACTED] for Roku<</>>"
    assert corpus.PLEX_TOKEN not in dumped(output)


async def test_tautulli_activity_masks_a_held_name() -> None:
    from test_kind_tautulli import ACTIVITY, by_cmd

    from mcparr.kinds.tautulli import TAUTULLI, Activity

    swapped = _swapped(ACTIVITY, "Example Viewer", corpus.TAUTULLI_KEY)
    with holding(corpus._held(corpus.KEYS)):
        output, _ = await call(TAUTULLI, "tautulli_activity", by_cmd({"get_activity": swapped}))
    assert isinstance(output, Activity)
    assert output.sessions[0].user == "<<untrusted:tautulli.session.user>>[REDACTED]<</>>"
    assert corpus.TAUTULLI_KEY not in dumped(output)


async def test_seerr_requests_mask_a_held_display_name() -> None:
    from test_kind_seerr import LIST, answers

    from mcparr.kinds.seerr import SEERR, Requests

    listed = _swapped(answers()[LIST], "Example Viewer", corpus.SEERR_KEY)
    with holding(corpus._held(corpus.KEYS)):
        output, _ = await call(SEERR, "seerr_requests", answers(**{LIST: listed}), {"limit": 3})
    assert isinstance(output, Requests)
    assert output.requests[0].requester == "<<untrusted:seerr.request.requester>>[REDACTED]<</>>"
    assert corpus.SEERR_KEY not in dumped(output)


async def test_seerr_titles_are_masked_under_sonarr_and_radarr() -> None:
    """The tool's own function passes the library's kind, ``sonarr`` or ``radarr``. A held key as
    written is hidden either way (the redactor does it too). A percent-encoded key only once the
    kind is on the masker, which the arr group's branch does: so this test holds with or without
    it."""
    from test_kind_seerr import answers, libraries

    from mcparr.kinds.seerr import SEERR, Requests

    series = [{"id": 1, "title": f"Show {corpus.SEERR_KEY}", "tvdbId": 81189}]
    movies = [{"id": 77, "title": "Film fake%2Dseerr%2Dkey%2D0000", "tmdbId": 603}]
    with holding(corpus._held(corpus.KEYS)):
        output, _ = await call(
            SEERR,
            "seerr_requests",
            answers(),
            {"limit": 3},
            others=libraries(series=series, movies=movies),
        )
    assert isinstance(output, Requests)
    shown = {r.title_from: r.title for r in output.requests}
    assert shown["tv"] == "<<untrusted:sonarr.title>>Show [REDACTED]<</>>"
    assert corpus.SEERR_KEY not in dumped(output)
    assert shown["films"] == "<<untrusted:radarr.title>>Film [REDACTED]<</>>"


async def test_maintainerr_collections_mask_a_held_title_word() -> None:
    from test_kind_maintainerr import answers

    from mcparr.kinds.maintainerr import MAINTAINERR, Collections

    [(path, found)] = answers().items()
    swapped = _swapped(found, "Old films", f"Old {FAKE_KEY}")
    with holding(corpus._held((FAKE_KEY,))):
        output, _ = await call(MAINTAINERR, "maintainerr_collections", {path: swapped})
    assert isinstance(output, Collections)
    assert FAKE_KEY not in dumped(output)
    assert "<<untrusted:maintainerr.collection.title>>Old [REDACTED]<</>>" in dumped(output)


async def test_kometa_last_run_masks_a_header_with_no_space_after_its_colon(
    tmp_path: Path,
) -> None:
    from test_kind_kometa import folder, last_run, run_log

    row = f"Plex Error: request headers X-Plex-Token:{corpus.PLEX_TOKEN} refused"
    logs = folder(tmp_path, run_log(sections={"Error": [(1, row)]}))
    with holding(corpus._held(corpus.KEYS)):
        output = await last_run(logs)
    assert output.last_run is not None
    [problem] = output.last_run.problems
    assert corpus.PLEX_TOKEN not in dumped(output)
    assert problem.message.startswith("<<untrusted:kometa.problem.message>>")
    assert "[REDACTED]" in problem.message
