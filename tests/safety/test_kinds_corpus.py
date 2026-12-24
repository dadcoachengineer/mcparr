"""What Docker, Tdarr and autobrr return today, held before each moves to the shared masker (#333,
steps 5 to 7).

1. Each kind's corpus (``masking_docker``, ``masking_tdarr``, ``masking_autobrr``) is the rows its
   snapshot holds, which a script made from main at ``masking_kinds.COMMIT``.
2. What each kind returns for every row, nothing held, keys held, and short words and user names
   held, is what main returned, but for the answers ``data/kinds_<kind>_changes.json`` lists. Each
   of those is explained (#357, #364, or a reason of its own kind: Docker's, or for Tdarr a
   held key written in an escape, or a held short word, that the masker hides), and shows nothing
   that main's answer hid. A branch that moves a kind lists the answers it changes there and
   explains each.
   The answers that already hid more than main's before any kind moved are also in
   ``data/kinds_before_move.json``, which no script writes and no move changes: a kind may never
   show more than it did there.
3. Every field a kind fences text in is reached by a row.
4. The lines of autobrr that today's host-name pass, its rule for a nick followed by digits and its
   rule for a short network value hide keep the part that is hidden hidden. These are not held
   values, so the move needs a pass of its own to keep them.
5. The answers do not depend on the hash seed.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from collections import Counter
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType
from typing import Any

import masking_autobrr
import masking_docker
import masking_kinds
import masking_tdarr
import pytest

from mcparr.safety.redact import holding, shows_other

KINDS: dict[str, ModuleType] = {
    "docker": masking_docker,
    "tdarr": masking_tdarr,
    "autobrr": masking_autobrr,
}
SNAPSHOT = {k: json.loads(masking_kinds.snapshot_of(k).read_text("utf-8")) for k in KINDS}
BEFORE = json.loads((masking_kinds.DATA / "kinds_before_move.json").read_text("utf-8"))
CHANGES = {k: json.loads(masking_kinds.changes_of(k).read_text("utf-8")) for k in KINDS}
FENCE = re.compile(r"<<untrusted:[a-z0-9_.]*>>|<</>>")
SEEDS = ("1", "2")
# A field whose text a kind keeps for itself, never fenced: Tdarr's stored file name.
UNFENCED = {"tdarr": {"file"}}
# A field whose text a kind keeps for itself, never fenced: Tdarr's stored file name.
UNFENCED = {"tdarr": {"file"}}
LINES = ("#357", "#364")
# What explains an answer of each kind: the two issues, and for the kinds that have moved to the
# shared masker (#333) their own reasons.
EXPLAINED = {
    "docker": (*LINES, *masking_docker.REASONS),
    "autobrr": LINES,
    "tdarr": (*LINES, masking_kinds.KEY_FORM, masking_kinds.SHORT_WORD),
}


@pytest.fixture(scope="module")
def now() -> dict[str, dict[str, list[Any]]]:
    """What this checkout returns for each kind, scenario and row."""
    return {k: masking_kinds.everything(m.rows(), m.returned) for k, m in KINDS.items()}


def _expected(kind: str) -> dict[str, list[Any]]:
    """Main's answers with each listed change applied."""
    found = {s: list(answers) for s, answers in SNAPSHOT[kind]["returned"].items()}
    for change in CHANGES[kind]:
        found[change["scenario"]][change["row"]] = change["now"]
    return found


def _texts(answer: Any) -> Iterator[str]:
    """The text of an answer, without its fence, each part of a list on its own."""
    if isinstance(answer, str):
        yield FENCE.sub("", answer)
    elif isinstance(answer, list):
        for part in answer:
            yield from _texts(part)


@pytest.mark.parametrize("kind", KINDS)
def test_the_snapshot_is_main_s_and_holds_the_rows_of_the_corpus(kind: str) -> None:
    assert SNAPSHOT[kind]["commit"] == masking_kinds.COMMIT
    assert SNAPSHOT[kind]["rows"] == json.loads(json.dumps(KINDS[kind].rows()))


@pytest.mark.parametrize("kind", KINDS)
def test_a_kind_returns_what_main_returned_but_for_the_listed_answers(
    now: dict[str, dict[str, list[Any]]], kind: str
) -> None:
    expected = _expected(kind)
    for scenario in masking_kinds.SCENARIOS:
        for i, (row, answer) in enumerate(
            zip(SNAPSHOT[kind]["rows"], now[kind][scenario], strict=True)
        ):
            assert answer == expected[scenario][i], (scenario, row)


@pytest.mark.parametrize("kind", KINDS)
def test_each_listed_answer_is_explained_and_shows_nothing_main_hid(kind: str) -> None:
    main = SNAPSHOT[kind]["returned"]
    for change in CHANGES[kind]:
        row = SNAPSHOT[kind]["rows"][change["row"]]
        assert change["why"] != "unexplained", row
        assert masking_kinds.why(row, change["scenario"], kind) == change["why"], row
        then = main[change["scenario"]][change["row"]]
        assert then != change["now"]
        for before, after in zip(_texts(then), _texts(change["now"]), strict=True):
            if change["why"] == masking_autobrr.FILE_NAME_REASON:
                # Only the listed texts, which the row names exactly, differ from main's.
                for shown, as_main in masking_autobrr.SHOWN_NAMES[row[2]]:
                    assert shown in after, (row, shown)
                    after = after.replace(shown, as_main)
            assert not shows_other(after, before), (row, before, after)


@pytest.mark.parametrize("kind", KINDS)
def test_no_answer_shows_more_than_it_did_before_the_kind_moved(
    now: dict[str, dict[str, list[Any]]], kind: str
) -> None:
    # Main's answer to these rows showed part of a password (#357, #364), so it is no measure here.
    assert len(BEFORE[kind]) == {"docker": 27, "tdarr": 24, "autobrr": 27}[kind]
    for old in BEFORE[kind]:
        answer = now[kind][old["scenario"]][old["row"]]
        for before, after in zip(_texts(old["answer"]), _texts(answer), strict=True):
            assert not shows_other(after, before), (old, answer)


def test_the_listed_answers_are_counted_by_their_reasons() -> None:
    found = Counter(c["why"] for k in KINDS for c in CHANGES[k])
    assert found == {
        "#357": 15 + 15 + 15,
        "#364": 12 + 9 + 12 + 4,  # 4: #476, the user name beside a password in a query
        # Docker's and autobrr's, which share one reason for a short held word
        "a held form main does not read": 10,
        "a short held word, in any case and inside a word": 7 + 8,
        "a first line of a stream cut at 8 KiB": 4,
        "a held key in a form main does not read": 8,
        "a host name that holds a network value is masked whole": 3,
        "an address at a network value is masked whole": 18,
        "a file or release name is not read as a host name": 21,
        # #444: six rows (a link's path, a key in it or not), in each of the three scenarios.
        "the path of a link is hidden whole": 18,
        masking_kinds.KEY_FORM: 8,
        masking_kinds.SHORT_WORD: 13,
    }


@pytest.mark.parametrize("kind", KINDS)
def test_every_field_a_kind_fences_text_in_is_reached_by_a_row(kind: str) -> None:
    source = Path(sys.modules[f"mcparr.kinds.{kind}"].__file__ or "").read_text("utf-8")
    called = set(
        re.findall(r'(?:text|message|fence|bounded_text)\(\s*(?:KIND,\s*)f?"([\w.]+)"', source)
    )
    reached = set(
        re.findall(rf"<<untrusted:{kind}\.([\w.]+)>>", json.dumps(SNAPSHOT[kind]["returned"]))
    )
    # A field a kind names in a variable is found by its fence: health output, and the match fields.
    assert called - reached - UNFENCED.get(kind, set()) == set()


def test_the_lines_of_autobrr_that_no_value_names_keep_their_hidden_part_hidden() -> None:
    assert len(masking_autobrr.MUST_STAY_HIDDEN) == 28
    for scenario in masking_kinds.SCENARIOS:
        with holding(masking_kinds.held(scenario)):
            for row, hidden in masking_autobrr.MUST_STAY_HIDDEN:
                shown = "".join(_texts(masking_autobrr.answer(row)))
                assert hidden not in shown, (scenario, row)
                assert "[REDACTED" in shown, (scenario, row)


@pytest.mark.parametrize("kind", KINDS)
def test_the_answers_do_not_depend_on_the_hash_seed(
    now: dict[str, dict[str, list[Any]]], kind: str
) -> None:
    script = str(Path(KINDS[kind].__file__ or ""))
    runs = [
        subprocess.Popen(
            [sys.executable, script],
            env={**os.environ, "PYTHONHASHSEED": seed},
            stdout=subprocess.PIPE,
            text=True,
        )
        for seed in SEEDS
    ]
    for run in runs:
        stdout, _ = run.communicate(timeout=300)
        assert run.returncode == 0
        assert json.loads(stdout) == json.loads(json.dumps(now[kind]))
