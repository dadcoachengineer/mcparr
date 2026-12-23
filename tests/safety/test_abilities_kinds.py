"""What Docker and autobrr will return with the masker's new abilities, held against what their code
returns today (#333, steps 6 and 7).

The yardstick is the kind's own code now (``autobrr._errors``, ``docker._line``,
``docker._health_message``) and, through it, the redactor. A prototype (``abilities_kinds``) makes
the call the moved kind will make, with the ability and none of the kind's own masking. For each
ability, over the kind's corpus and random texts: nothing shows that the code today hides
(``shows_other``), under each of the three scenarios of ``masking_kinds`` (nothing held, keys held,
short words and user names too). Without the ability, the same rows do show more: the ablations.

``MCPARR_ABILITY_TEXTS`` is how many random texts each check reads (400 in the suite; the build
ran 20,000 for each kind and each scenario).
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterator

import masking_autobrr
import masking_docker
import masking_kinds
import pytest

from mcparr.kinds import docker as dk
from mcparr.safety.redact import holding
from safety import abilities_kinds as proto
from safety.abilities_kinds import (
    autobrr_proto,
    autobrr_texts,
    autobrr_today,
    docker_first_proto,
    docker_first_today,
    docker_health_proto,
    docker_health_today,
    docker_texts,
    shows_more_than,
)

COUNT = int(os.environ.get("MCPARR_ABILITY_TEXTS", "400"))
# A health output is 4 KB, and a line is cut at many places, so Docker's checks read fewer.
DOCKER_COUNT = COUNT // 15
SEED = 20261222
FIELD = "network.error"


def _network_rows() -> list[tuple[int, str]]:
    return [(row[1], row[2]) for row in masking_autobrr.rows() if row[0] == "network"]  # type: ignore[misc]


def _autobrr_cases(
    count: int, scenarios: tuple[str, ...] = masking_kinds.SCENARIOS
) -> Iterator[tuple[str, int, str]]:
    """(scenario, network, text): the corpus under each scenario, then ``count`` random texts, each
    under one scenario in turn."""
    for scenario in scenarios:
        for index, text in _network_rows():
            yield scenario, index, text
    for n, (index, text) in enumerate(autobrr_texts(SEED, count)):
        yield scenarios[n % len(scenarios)], index, text


def _shown_more_in_autobrr(
    count: int, scenarios: tuple[str, ...] = masking_kinds.SCENARIOS, **abilities: bool
) -> list[tuple[str, int, str]]:
    found = []
    for scenario, index, text in _autobrr_cases(count, scenarios):
        network = masking_autobrr.NETWORKS[index]
        with holding(masking_kinds.held(scenario)):
            ours = autobrr_proto(FIELD, text, network, **abilities)
            if shows_more_than(ours, autobrr_today(FIELD, text, network)):
                found.append((scenario, index, text))
    return found


def test_autobrr_shows_nothing_with_the_three_abilities_that_its_code_hides_today() -> None:
    assert _shown_more_in_autobrr(COUNT) == []


@pytest.mark.parametrize("without", ["then", "anywhere", "digits"])
def test_autobrr_needs_each_of_the_three_abilities(without: str) -> None:
    # The same rows show what the code hides today once an ability is taken away: each is needed.
    shown = _shown_more_in_autobrr(150, ("none",), **{without: False})
    assert len(shown) >= 5, without


@pytest.mark.parametrize("scenario", masking_kinds.SCENARIOS)
def test_autobrrs_lines_that_must_stay_hidden_stay_hidden(scenario: str) -> None:
    with holding(masking_kinds.held(scenario)):
        for row, hidden in masking_autobrr.MUST_STAY_HIDDEN:
            index, text = row[1], row[2]
            assert isinstance(index, int)
            assert isinstance(text, str)
            shown = autobrr_proto(FIELD, text, masking_autobrr.NETWORKS[index])
            assert shown is not None
            assert hidden not in shown, (scenario, row)
            assert "[REDACTED" in shown, (scenario, row)


# --- Docker -------------------------------------------------------------------------------------


def _first_lines(count: int) -> Iterator[tuple[str, str]]:
    """(scenario, line): each line of the corpus cut at every twenty-third place from its start,
    then random lines that start in a value."""
    for scenario in masking_kinds.SCENARIOS:
        for line in masking_docker.LINES:
            for cut in range(0, min(len(line), 400), 23):
                yield scenario, line[cut:]
    for n, line in enumerate(docker_texts(SEED, count)):
        yield masking_kinds.SCENARIOS[n % 3], line


def _health_outputs(count: int) -> Iterator[tuple[str, str]]:
    """(scenario, output): a check's output as Docker cut it at 4,096 bytes with a run Docker's
    cut hides in front (it takes less room once masked, so the end comes into view), ending at
    each place of each line."""
    pad = "0123456789abcdef" * 300

    def cut(piece: str) -> str:
        room = dk.MAX_HEALTH_OUTPUT_BYTES - len(piece.encode("utf-8", "replace"))
        return f"{pad[: max(room - 1, 0)]} {piece}..."

    for scenario in masking_kinds.SCENARIOS:
        for line in masking_docker.LINES:
            for end in range(1, min(len(line), 300), 41):
                yield scenario, cut(line[:end])
    for n, piece in enumerate(docker_texts(SEED + 1, count)):
        yield masking_kinds.SCENARIOS[n % 3], cut(piece)


def _shown_more(
    cases: Iterator[tuple[str, str]],
    ours: Callable[[str], str | None],
    today: Callable[[str], str | None],
) -> list[tuple[str, str]]:
    found = []
    for scenario, text in cases:
        with holding(masking_kinds.held(scenario)):
            if shows_more_than(ours(text), today(text)):
                found.append((scenario, text))
    return found


def test_docker_shows_nothing_at_the_start_of_a_stream_that_its_code_hides_today() -> None:
    assert _shown_more(_first_lines(DOCKER_COUNT), docker_first_proto, docker_first_today) == []


def test_docker_shows_nothing_at_the_end_of_a_cut_health_output_that_its_code_hides_today() -> None:
    assert (
        _shown_more(_health_outputs(DOCKER_COUNT), docker_health_proto, docker_health_today) == []
    )


def test_docker_trims_one_character_of_a_health_output_but_three_of_a_log_line(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The health output's trim is ``trim_held(end=True)``, which hides from one character: with the
    # least of a log line's, the same outputs show what today's code hides.
    monkeypatch.setattr(proto, "HEALTH_LEAST", 3)
    cases = ((s, t) for s, t in _health_outputs(0) if s == "short")
    assert len(_shown_more(cases, docker_health_proto, docker_health_today)) >= 5
