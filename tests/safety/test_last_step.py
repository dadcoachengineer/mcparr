"""The last step shows no character that the passes before it hide (#357, #364).

``redact()`` runs main's passes, and then one last step (``redact._last_step``) over each output
they give. The step only replaces shown text by a marker, or widens a marker, so what it shows is
a part of what the passes alone show. The test computes the passes alone with the step off, so
it needs no stored copy of main's output, and checks it for each function (``redact()``,
``text()``, ``message()`` and the shared masker), on the committed corpora, on the texts of the
comparison tool, and on a seeded random set, with nothing held and with the values of a config.

All values are fake; addresses are documentation ones.
"""

from __future__ import annotations

import json
import re
from collections.abc import Iterator
from contextlib import contextmanager, nullcontext
from pathlib import Path

import pytest

from mcparr.kinds.common import message, text, unfenced
from mcparr.safety import redact as redactor
from mcparr.safety.masker import Category, Declared, Literal, mask
from mcparr.safety.redact import TRUNCATED, HeldSecrets, holding, redact
from safety import shapes, shapes_build
from safety.shapes_logins import texts as random_texts

DATA = Path(__file__).parent / "data"
_MARKER = re.compile(r"\[REDACTED(?:-[A-Z]+)?\]")


@contextmanager
def _step(on: bool) -> Iterator[None]:
    token = redactor._LAST_STEP.set(on)
    try:
        yield
    finally:
        redactor._LAST_STEP.reset(token)


def _paths(value: str, held: dict[str, str]) -> dict[str, str]:
    users = [name for name, kind in held.items() if kind == "user_name"]
    secrets = HeldSecrets(list(held), user_names=users) if held else None
    declared = Declared(tuple(Literal(name, Category(kind)) for name, kind in held.items()))
    with holding(secrets) if secrets else nullcontext():
        masked = mask(value, declared)
        return {
            "redact": redact(value),
            "text": unfenced(text("s", "f", value)),
            "message": unfenced(message("s", "f", value)),
            "masker text": unfenced(text("s", "f", value, declared=declared)),
            "masker": "" if masked is None else masked,
        }


def _shown(output: str) -> str:
    return _MARKER.sub("", output)


def _is_part_of(small: str, large: str) -> bool:
    rest = iter(large)
    return all(char in rest for char in small)


def _shows_more(value: str, held: dict[str, str]) -> str | None:
    with _step(True):
        now = _paths(value, held)
    with _step(False):
        main = _paths(value, held)
    for path, output in now.items():
        if not _is_part_of(_shown(output), _shown(main[path])):
            return f"{value!r} {path} held {sorted(held)}: main {main[path]!r}, now {output!r}"
    return None


def _corpus() -> list[str]:
    found: list[str] = []
    names = DATA / "schemeless_hex_names_main_edff057.json"
    found += [row[0] for row in json.loads(names.read_text("utf-8"))]
    login = json.loads((DATA / "schemeless_password_main_2871863.json").read_text("utf-8"))
    found += [row["text"] for row in login["rows"]]
    amp = json.loads((DATA / "redact_ampersand_main_edff057.json").read_text("utf-8"))
    found += [row["text"] for row in amp]
    rare = json.loads((DATA / "rare_forms_harmless_main_491402c.json").read_text("utf-8"))
    found += [row[0] for row in rare]
    return found


def test_nothing_that_main_hides_is_shown_on_the_corpora() -> None:
    # Every third text: the corpora are the same shapes in many forms (#379).
    shows = [found for value in _corpus()[::3] if (found := _shows_more(value, {}))]
    assert not shows, "\n".join(shows[:10])


def _sample() -> list[shapes_build.Text]:
    """The texts of the comparison tool that cover each pair of a config and a kind of piece (a
    cause the tool names) once or more: the first text that has a pair not yet covered, in the
    order the tool makes them. About 4% of them, as the full set took 47 s (#379)."""
    left = {(item.config, tag) for item in shapes_build.texts() for tag in item.tags}
    chosen: list[shapes_build.Text] = []
    for item in shapes_build.texts():
        found = {(item.config, tag) for tag in item.tags} & left
        if found:
            chosen.append(item)
            left -= found
    return chosen


def test_the_sample_of_the_comparison_tools_texts_holds_each_cause_and_each_config() -> None:
    everything = shapes_build.texts()
    sample = _sample()
    assert {(item.config, tag) for item in sample for tag in item.tags} == {
        (item.config, tag) for item in everything for tag in item.tags
    }
    assert {item.config for item in sample} == set(shapes.CONFIGS)
    assert len(sample) < len(everything) // 10


def test_nothing_that_main_hides_is_shown_on_the_texts_of_the_comparison_tool() -> None:
    built = _sample()
    assert len(built) > 900
    shows = [
        found for item in built if (found := _shows_more(item.text, shapes.CONFIGS[item.config]))
    ]
    assert not shows, "\n".join(shows[:10])


@pytest.mark.parametrize("seed", [1, 2, 3])
def test_nothing_that_main_hides_is_shown_on_random_logins(seed: int) -> None:
    shows = [found for value in random_texts(seed, 700) if (found := _shows_more(value, {}))]
    assert not shows, "\n".join(shows[:10])


def test_a_notice_of_a_cut_is_not_taken_in() -> None:
    with _step(True):
        cut = redact("x" * 300_000 + " password=abc&def")
    assert cut.endswith(TRUNCATED)
    assert cut.count(TRUNCATED) == 1


@pytest.mark.timing
@pytest.mark.parametrize(
    "value",
    [
        "x:hello![REDACTED-EMAIL]",
        "password=[REDACTED]&[REDACTED]&[REDACTED]",
        "[REDACTED-EMAIL]" * 2000,
        "a:" * 50_000,
        "a:b!" * 50_000,
        "&" * 100_000,
        "password=a" + "&b" * 50_000,
        "[REDACTED-IP]" * 1_500,
        "[REDACTED-IP][REDACTED]" * 800,
        ":[REDACTED]" * 1_500,
    ],
)
def test_a_marker_written_in_the_input_is_taken_in_and_the_time_stays_linear(value: str) -> None:
    import time

    def best(text: str) -> float:  # of three, as another process may take the core
        times = []
        for _ in range(3):
            start = time.perf_counter()
            redactor._last_step(text)
            times.append(time.perf_counter() - start)
        return min(times)

    # The last "@" lets every pattern look at the run before it.
    short, long = best(value + "@"), best(value * 4 + "@")
    assert long < max(short * 8, 0.2)


def test_the_step_can_be_left_out_to_give_what_the_passes_before_it_give() -> None:
    with _step(False):
        assert redact("password=a&b") == "password=[REDACTED]&b"
        assert redact("user:p!w@192.0.2.1") == "user:p![REDACTED-EMAIL]"
    with _step(True):
        assert redact("password=a&b") == "password=[REDACTED]"
