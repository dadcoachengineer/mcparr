"""What autobrr will return with the masker's new abilities, held against what its code returns
today (#333, step 7). Docker has moved: ``test_masker_docker`` holds it.

The yardstick is the kind's own code now (``autobrr_before``) and, through it, the redactor. A
prototype (``abilities_kinds``) makes the call the moved kind will make, with the ability and
none of the kind's own masking. For each ability, over the kind's corpus and random texts: nothing
shows that the code today hides
(``shows_other``), under each of the three scenarios of ``masking_kinds`` (nothing held, keys held,
short words and user names too). Without the ability, the same rows do show more: the ablations.

``MCPARR_ABILITY_TEXTS`` is how many random texts each check reads (400 in the suite; the build
ran 20,000 for each kind and each scenario).
"""

from __future__ import annotations

import os
from collections.abc import Iterator

import masking_autobrr
import masking_kinds
import pytest

from mcparr.safety.redact import holding
from safety.abilities_kinds import (
    autobrr_proto,
    autobrr_texts,
    autobrr_today,
    shows_more_than,
)

COUNT = int(os.environ.get("MCPARR_ABILITY_TEXTS", "400"))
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
            # The longest text first: one listed text holds another.
            for shown, as_main in sorted(
                (p for pairs in masking_autobrr.SHOWN_NAMES.values() for p in pairs),
                key=lambda pair: -len(pair[0]),
            ):
                ours = ours.replace(shown, as_main) if ours is not None else None
            if shows_more_than(ours, autobrr_today(FIELD, text, network)):
                found.append((scenario, index, text))
    return found


def test_autobrr_shows_nothing_with_the_three_abilities_that_its_code_hides_today() -> None:
    assert _shown_more_in_autobrr(COUNT) == []


@pytest.mark.parametrize("without", ["then", "anywhere"])
def test_autobrr_needs_the_abilities_that_the_rows_need(without: str) -> None:
    # The same rows show what the code hides today once an ability is taken away: each is needed.
    shown = _shown_more_in_autobrr(150, ("none",), **{without: False})
    assert len(shown) >= 5, without


def test_autobrr_needs_the_digits_ability_for_a_nick_with_digits_after_it() -> None:
    # The kind's own pass for a short value finds it too, so it is the masker alone that needs the
    # ability: "bob2" is the nick "bob" with a digit, as 0.4.1 read it (#208).
    network = {"nick": "bob", "server": "irc.example.net"}
    text = "nick bob2 refused"
    with_it = autobrr_proto(FIELD, text, network, then=False)
    without = autobrr_proto(FIELD, text, network, then=False, digits=False)
    assert with_it is not None
    assert without is not None
    assert "bob" not in with_it
    assert "bob" in without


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
