"""The arr family on the shared masker (#333, step 3, PR 4): Sonarr, Radarr, Prowlarr, Bazarr and
Recyclarr, against the working definition's bar.

1. Realistic text is as main (``2871863``) returned it: ``masking_arr.rows`` is 1,156 calls of
   ``text()``, each run with nothing held, with long keys, also with the short passwords ``plex``
   and ``movies``, and also with user names held, under three hash seeds. Each line that
   differs is in ``data/arr_changes.json`` with its kinds, which the tests check from the two
   outputs alone (``masking_arr.kinds_of``): a held key in an encoding main misses, a short
   password main shows, the space after a header's colon, a cut that no longer splits a marker.
   No difference shows what main hid, and none hides whole a text main hid in part.
2. With the switch off, the kinds return main's lines exactly: the snapshot is what main gives.
3. The switch reaches each tool: a held key in an HTML reference, which main shows, is masked in
   the text each service returns.
4. No module of the group masks, fences or reads a line on its own: all its text goes through
   ``text()`` and ``message()``.
"""

from __future__ import annotations

import importlib
import json
import os
import pkgutil
import re
import subprocess
import sys
from collections import Counter
from pathlib import Path
from typing import Any

import masking_arr
import masking_coverage
import pytest
from kind_harness import call, dumped

from mcparr import kinds, tools
from mcparr.kinds import bazarr, common, prowlarr, radarr, recyclarr, servarr, sonarr
from mcparr.kinds.bazarr import BAZARR
from mcparr.kinds.prowlarr import PROWLARR
from mcparr.kinds.radarr import RADARR
from mcparr.kinds.recyclarr import RECYCLARR
from mcparr.kinds.sonarr import SONARR
from mcparr.safety.redact import HeldSecrets, holding
from mcparr.service import clean_result
from safety.test_masker import SEEDS

pytestmark = pytest.mark.anyio

SNAPSHOT = json.loads(masking_arr.SNAPSHOT.read_text(encoding="utf-8"))
CHANGES = json.loads(masking_arr.CHANGES.read_text(encoding="utf-8"))
ROWS = SNAPSHOT["rows"]
MAIN = SNAPSHOT["returned"]
KINDS = ("encoded", "short", "header space", "cut")


@pytest.fixture(scope="module")
def seeded() -> dict[str, Any]:
    """What a process gives under each hash seed, all run at once."""
    script = str(Path(masking_arr.__file__))
    runs = {
        seed: subprocess.Popen(
            [sys.executable, script],
            env={**os.environ, "PYTHONHASHSEED": seed},
            stdout=subprocess.PIPE,
            text=True,
        )
        for seed in SEEDS
    }
    out: dict[str, Any] = {}
    for seed, run in runs.items():
        stdout, _ = run.communicate(timeout=600)
        assert run.returncode == 0, seed
        out[seed] = json.loads(stdout)
    return out


def _expected() -> dict[str, list[str | None]]:
    """Main's output with each listed difference applied."""
    found = {s: list(lines) for s, lines in MAIN.items()}
    for change in CHANGES:
        found[change["scenario"]][change["row"]] = change["now"]
    return found


# --- 1. realistic text is as main returned it, but for the table of differences -----------------


def test_the_snapshot_is_main_s() -> None:
    assert SNAPSHOT["commit"] == masking_arr.COMMIT
    assert SNAPSHOT["keys"] == list(masking_arr.KEYS)
    assert SNAPSHOT["short"] == list(masking_arr.SHORT)
    assert SNAPSHOT["user_names"] == list(masking_arr.USER_NAMES)
    assert masking_arr.rows() == ROWS
    assert len(ROWS) > 1000
    assert {row[0] for row in ROWS} == set(masking_arr.KINDS)
    assert set(MAIN) == set(masking_arr.SCENARIOS)


@pytest.mark.parametrize("seed", SEEDS)
def test_the_corpus_is_returned_as_main_returned_it_but_for_the_table(
    seed: str, seeded: dict[str, Any]
) -> None:
    assert seeded[seed] == _expected()


def test_no_listed_difference_has_a_problem() -> None:
    for change in CHANGES:
        before = MAIN[change["scenario"]][change["row"]]
        assert masking_arr.problem(change["scenario"], before, change["now"]) is None


def test_each_difference_has_a_kind_that_its_two_outputs_show() -> None:
    assert CHANGES
    for change in CHANGES:
        scenario, row = change["scenario"], change["row"]
        before, after = MAIN[scenario][row], change["now"]
        kinds = masking_arr.kinds_of(scenario, before, after)
        assert kinds, (scenario, ROWS[row])
        assert kinds == change["kinds"], (scenario, ROWS[row])
        assert set(kinds) <= set(KINDS)


def test_a_difference_shows_nothing_main_hid() -> None:
    for change in CHANGES:
        before = MAIN[change["scenario"]][change["row"]]
        assert masking_arr.hides_more(before, change["now"]), ROWS[change["row"]]


def test_no_text_main_hid_in_part_is_hidden_whole() -> None:
    for change in CHANGES:
        before = masking_arr.inner(MAIN[change["scenario"]][change["row"]])
        if masking_arr.inner(change["now"]) == "[REDACTED]":
            assert not masking_arr._MARKER.search(before), ROWS[change["row"]]


def test_nothing_held_changes_only_where_a_cut_would_split_a_marker() -> None:
    # An allowed difference: the bar says a cut never splits a marker, and it hides more.
    nothing = [c for c in CHANGES if c["scenario"] == "none"]
    assert nothing
    assert {tuple(c["kinds"]) for c in nothing} == {("cut",)}
    for change in nothing:
        assert len(ROWS[change["row"]][3]) > ROWS[change["row"]][2]


def test_user_names_held_change_no_line_beyond_the_long_keys() -> None:
    keyed = {(c["row"], tuple(c["kinds"])): c["now"] for c in CHANGES if c["scenario"] == "keys"}
    named = {(c["row"], tuple(c["kinds"])): c["now"] for c in CHANGES if c["scenario"] == "users"}
    assert named == keyed


def test_the_kinds_are_counted() -> None:
    counts = Counter((c["scenario"], tuple(c["kinds"])) for c in CHANGES)
    assert counts == {
        ("none", ("cut",)): 6,
        ("keys", ("encoded",)): 76,
        ("keys", ("cut",)): 6,
        ("users", ("encoded",)): 76,
        ("users", ("cut",)): 6,
        ("short", ("encoded",)): 76,
        ("short", ("short",)): 101,
        ("short", ("short", "header space")): 11,
        ("short", ("cut",)): 6,
    }


def test_a_short_password_is_hidden_in_any_case_and_inside_a_word() -> None:
    lines = {
        ROWS[c["row"]][3]: masking_arr.inner(c["now"])
        for c in CHANGES
        if c["scenario"] == "short" and c["kinds"] == ["short"]
    }
    assert lines["Movies"] == "[REDACTED]"
    assert lines["The mediaplex service and the moviesite"] == (
        "The media[REDACTED] service and the [REDACTED]ite"
    )


# --- 2. with the switch off, the group is main --------------------------------------------------


def test_with_the_switch_off_the_group_returns_main_s_lines(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(common, "_MASKER_KINDS", set())
    assert masking_arr.everything(ROWS) == MAIN


def test_the_switch_is_on_for_each_service_of_the_group() -> None:
    assert set(masking_arr.KINDS) <= common._MASKER_KINDS


# --- 3. the switch reaches each tool ------------------------------------------------------------

# A held key written as HTML references: main shows it, the masker hides it (bar 2).
REF = "fake&#45;api-key-0000"
PLAIN = "fake-api-key-0000"


def _shows_no_key(output: object) -> None:
    body = dumped(output)  # type: ignore[arg-type]
    assert "[REDACTED]" in body
    for form in (REF, "fake&amp;#45;api", PLAIN):
        assert form not in body


async def test_sonarr_masks_a_held_key_in_its_queue_and_health() -> None:
    queue = {
        "totalRecords": 1,
        "records": [
            {
                "title": f"Show.S01E01.{REF}.1080p-GRP",
                "series": {"title": f"Show {REF}"},
                "episode": {"title": f"Pilot {REF}", "seasonNumber": 1, "episodeNumber": 1},
                "downloadClient": f"qBittorrent {REF}",
                "indexer": f"Example {REF}",
                "errorMessage": f"stalled {REF}",
                "statusMessages": [{"messages": [f"No files in /downloads/{REF}"]}],
            }
        ],
    }
    health = [{"source": "IndexerStatusCheck", "type": "warning", "message": f"down {REF}"}]
    with holding(masking_arr.held("keys")):
        output, _ = await call(SONARR, "sonarr_queue", {"/api/v3/queue": queue})
        status, _ = await call(
            SONARR,
            "sonarr_status",
            {"/api/v3/system/status": {"version": "4.0.1.1"}, "/api/v3/health": health},
        )
    data = output.model_dump()["items"][0]
    for value in (
        data["release"],
        data["item"]["series"],
        data["item"]["title"],
        data["download_client"],
        data["indexer"],
        data["error"],
        data["messages"][0],
    ):
        assert "[REDACTED]" in value
    _shows_no_key(output)
    _shows_no_key(status)


async def test_radarr_masks_a_held_key_in_its_queue_and_history() -> None:
    queue = {
        "totalRecords": 1,
        "records": [
            {
                "title": f"Movie.{REF}",
                "movie": {"title": f"Movie {REF}", "year": 2021},
                "errorMessage": f"stalled {REF}",
            }
        ],
    }
    history = {
        "totalRecords": 1,
        "records": [
            {"sourceTitle": f"Movie.{REF}", "eventType": "grabbed", "movie": {"title": "Movie"}}
        ],
    }
    with holding(masking_arr.held("keys")):
        output, _ = await call(RADARR, "radarr_queue", {"/api/v3/queue": queue})
        past, _ = await call(RADARR, "radarr_history", {"/api/v3/history": history})
    _shows_no_key(output)
    _shows_no_key(past)


async def test_prowlarr_masks_a_held_key_in_its_indexers_and_history() -> None:
    listed = [{"id": 1, "name": f"Example {REF}", "protocol": "torrent", "enable": True}]
    events = {
        "totalRecords": 1,
        "records": [
            {
                "indexerId": 1,
                "eventType": "releaseGrabbed",
                "data": {"query": f"show {REF}", "grabTitle": f"Show.{REF}", "source": REF},
            }
        ],
    }
    answers = {"/api/v1/indexer": listed, "/api/v1/indexerstatus": [], "/api/v1/history": events}
    with holding(masking_arr.held("keys")):
        indexers, _ = await call(PROWLARR, "prowlarr_indexers", answers)
        past, _ = await call(PROWLARR, "prowlarr_history", answers)
    _shows_no_key(indexers)
    _shows_no_key(past)


async def test_bazarr_masks_a_held_key_in_its_health_and_history() -> None:
    health = {"data": [{"object": f"/tv/{REF}", "issue": f"Path does not exist {REF}"}]}
    events = {
        "total": 1,
        "data": [
            {
                "seriesTitle": f"Show {REF}",
                "episodeTitle": f"Pilot {REF}",
                "episode_number": "1x01",
                "description": f"English subtitles from {REF}",
            }
        ],
    }
    with holding(masking_arr.held("keys")):
        status, _ = await call(BAZARR, "bazarr_status", {"/api/system/health": health})
        past, _ = await call(BAZARR, "bazarr_history", {"/api/episodes/history": events})
    _shows_no_key(status)
    _shows_no_key(past)


async def test_recyclarr_masks_a_held_key_in_its_instance_names_and_problems(
    tmp_path: Path,
) -> None:
    name = f"main-{REF}"
    lines = [
        "[2026-12-16 03:00:06 INF] " + f"{name}: Processing Sonarr server {name}",
        "[2026-12-16 03:00:12 ERR] " + f"{name}: failed with X-Api-Key:{REF}",
        "[2026-12-16 03:00:12 INF] "
        + "Sync job 0f8e6c2a-1b3d-4e5f-8a9b-0c1d2e3f4a5b completed with status Partial",
    ]
    server = tmp_path / "logs" / "server"
    server.mkdir(parents=True)
    (server / "recyclarr-server_2026-12-16_02-59-00.debug.log").write_text("\n".join(lines) + "\n")
    with holding(masking_arr.held("keys")):
        output, _ = await call(RECYCLARR, "recyclarr_last_run", {}, files=[tmp_path / "logs"])
    body = dumped(output)
    assert "[REDACTED]" in body
    for form in (REF, "fake&amp;#45;api", PLAIN):
        assert form not in body


# --- 4. the group's modules do not mask on their own --------------------------------------------


@pytest.mark.parametrize("kind", masking_arr.KINDS)
def test_a_module_of_the_group_has_no_masking_or_fencing_of_its_own(kind: str) -> None:
    source = (Path(masking_arr.HERE).parent / "src" / "mcparr" / "kinds" / f"{kind}.py").read_text(
        encoding="utf-8"
    )
    assert re.search(r"\b(redact|fence|one_line|mask|mask_text|redacted)\(", source) is None
    assert f"use_masker({kind.upper()})" in source or "use_masker(KIND)" in source


# --- 5. every text call is in the corpus, and what is left alone is left alone on purpose --------

MODULES = (sonarr, radarr, prowlarr, bazarr, recyclarr)
CASES = [(row[0], row[1], row[3]) for row in ROWS]


def _called() -> set[str]:
    """Each ``kind.field`` a module calls ``text()`` or ``message()`` for, with the calls of
    ``servarr``'s shared helpers counted for the kinds that use them."""
    found = {f"{m.KIND}.{f}" for m in MODULES for f in masking_coverage.called_fields(m)}
    shared = masking_coverage.called_fields(servarr)
    for module in (sonarr, radarr):
        found |= {f"{module.KIND}.{f}" for f in shared}
    found.add("prowlarr.health.message")  # read_status
    assert "read_status" in vars(prowlarr)
    assert "status_messages" not in vars(prowlarr)
    return found


def test_every_text_call_of_the_group_is_in_the_corpus() -> None:
    assert masking_coverage.uncovered(MODULES, CASES) == set()
    assert _called() == {f"{service}.{field}" for service, field, _ in CASES}


def test_only_seerr_masks_a_text_under_a_name_that_is_not_its_own() -> None:
    """Seerr's list of requests shows titles of Sonarr and Radarr, under their names. ``servarr``
    holds the calls both share, and ``common`` the one ``message()`` makes."""
    found: dict[str, set[str]] = {}
    for package in (kinds, tools):
        for module in pkgutil.iter_modules(package.__path__):
            source = importlib.import_module(f"{package.__name__}.{module.name}")
            if fields := masking_coverage.calls_for_another(source):
                found[module.name] = fields
    assert found == {
        "seerr": {"title"},
        "servarr": {"queue.message", "health.message"},
        "common": {masking_coverage.NOT_A_CONSTANT},
    }


@pytest.mark.parametrize("scenario", masking_arr.SCENARIOS)
def test_a_title_is_masked_as_every_text_of_its_service(scenario: str) -> None:
    """The field that Seerr's titles have. ``tests/test_kind_seerr.py`` makes the call itself."""
    rows = [row for row in ROWS if row[0] in ("sonarr", "radarr")]
    titles = [[row[0], "title", *row[2:]] for row in rows]
    assert len(titles) > 100
    given = [masking_arr.inner(t) for t in masking_arr.returned(titles, scenario)]
    assert given == [masking_arr.inner(t) for t in masking_arr.returned(rows, scenario)]


@pytest.mark.parametrize(
    "call",
    [
        'text(KIND, "new.field", x)',
        'message(KIND, "new.field", x)',
        'text(service=KIND, field="new.field", value=x)',
        'common.text(KIND, "new.field", x)',
        'shown(KIND, "new.field", x)',
    ],
)
def test_a_new_call_is_found_however_it_is_written(
    call: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    source = f"from mcparr.kinds.common import text as shown\noutput.text()\n{call}\n"
    monkeypatch.setattr("masking_coverage.inspect.getsource", lambda _: source)
    assert masking_coverage.called_fields(sonarr) == {"new.field"}
    assert masking_coverage.calls_for_another(sonarr) == set()


# Text these services return that goes through neither ``text()`` nor ``message()``, on main too,
# and is left alone on purpose. Each is a value of a fixed shape, not free text, and the service's
# last check (``McpService._run``: ``clean_result`` removes held values from the whole result, or
# the result is refused) covers a held value in it. A shape cannot hold an address, a URL or an
# email, but a word can be a login MCParr does not hold: none of these fields is one a person
# types, except as noted.
LEFT_ALONE = {
    "sonarr/radarr status, tracked_status, tracked_state, protocol": "word(): letters, digits, "
    "dash, underscore and space, 40 at most",
    "sonarr/radarr/prowlarr health source, type; branch": "word()",
    "sonarr/radarr imdb_id, quality": "word()",
    "sonarr/radarr/prowlarr/bazarr/recyclarr dates and times": "when(): an ISO 8601 time",
    "sonarr/radarr/prowlarr version": "clean_version(): a version number",
    "prowlarr protocol, privacy, event, query_type": "word()",
    "bazarr language name, provider, timestamp": "word()",
    "bazarr language code, score": "a regex: letters, digits, "
    "dash, dot, percent (an address-shaped score would pass, but Bazarr writes its own there)",
    "bazarr parsed time": "a regex of digits and ./:, - (an address-shaped value would pass, "
    "but Bazarr writes its own time there)",
    "recyclarr status, instance status": "word(), 20 at most",
    "recyclarr source, ended, service, unknown_reason": "a Literal of MCParr's own values",
}


def test_what_is_left_alone_has_a_reason() -> None:
    assert all(LEFT_ALONE.values())


async def test_the_last_check_covers_a_held_key_in_a_field_left_alone() -> None:
    """A held key in Sonarr's ``status``, which no masker reads, is removed by the check
    ``McpService._run`` runs over the whole result."""
    key = masking_arr.KEYS[0]
    held = HeldSecrets((key,))
    queue = {"totalRecords": 1, "records": [{"status": key, "protocol": key}]}
    output, _ = await call(SONARR, "sonarr_queue", {"/api/v3/queue": queue})
    structured = output.model_dump(mode="json")
    assert held.appears_in(json.dumps(structured))
    assert key not in json.dumps(clean_result(type(output), structured, held))


# --- 6. the rule that classes a difference cannot hide a real one --------------------------------

_FENCE = "<<untrusted:sonarr.queue.title>>{}<</>>"


@pytest.mark.parametrize(
    ("scenario", "main", "now", "why"),
    [
        # A difference of no kind: a held key is shown instead of hidden, or text is only changed.
        ("keys", _FENCE.format("a [REDACTED] b"), _FENCE.format("a b c"), "no kind"),
        # A difference that has a kind (the space after a colon let go) but shows a word main hid.
        (
            "none",
            _FENCE.format("X-Token: [REDACTED] c"),
            _FENCE.format("X-Token:[REDACTED] c d"),
            "shows what main hid",
        ),
        # A text main hid in part, now hidden whole.
        (
            "short",
            _FENCE.format("Movies [REDACTED] x"),
            _FENCE.format("[REDACTED]"),
            "hides whole what main hid in part",
        ),
        (
            "keys",
            _FENCE.format("X-Token: [REDACTED] " + masking_arr.KEYS[0].replace("-", "&#45;")),
            _FENCE.format("X-Token:[REDACTED] " + masking_arr.KEYS[0].replace("-", "&#45;")),
            "a held key shows",
        ),
    ],
)
def test_a_wrong_output_is_not_taken_for_an_allowed_difference(
    scenario: str, main: str, now: str, why: str
) -> None:
    assert masking_arr.problem(scenario, main, now) == why
