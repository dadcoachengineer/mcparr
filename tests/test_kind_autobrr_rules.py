"""autobrr's size rule for nested lists, and the rule for the letters of the held values' mark,
each held by a test of its own before the kind moves to the shared masker (#333).

A test here fails when its rule is taken out, which the tests that existed did not: the cap tests
read the cap from the constant (so they held any value), and no test put a short network value
beside the mark's letters."""

from __future__ import annotations

import pytest
from masking_autobrr import read_errors

from mcparr.kinds import autobrr as ab
from mcparr.safety.redact import HELD_MARK, REDACTED


def test_a_network_lists_a_hundred_channels_and_counts_the_rest() -> None:
    channels = [{"name": f"#chan{n:03d}"} for n in range(150)]
    [found] = ab._networks([{"id": 1, "channels": channels}])
    assert len(found.channels) == 100
    assert found.channels[-1].name == "<<untrusted:autobrr.channel.name>>#chan099<</>>"
    assert (found.channels_total, found.channels_truncated) == (150, True)


def test_a_network_of_a_hundred_channels_is_not_cut() -> None:
    [found] = ab._networks([{"id": 1, "channels": [{"name": f"#c{n}"} for n in range(100)]}])
    assert (len(found.channels), found.channels_truncated) == (100, False)


def test_a_filter_lists_a_hundred_indexers_and_counts_the_rest() -> None:
    indexers = [{"name": f"idx{n:03d}"} for n in range(150)]
    found = ab._filter({"id": 1, "indexers": indexers}, detail=False)
    assert len(found.indexers) == 100
    assert found.indexers[-1] == "<<untrusted:autobrr.indexer.name>>idx099<</>>"
    assert (found.indexers_total, found.indexers_truncated) == (150, True)


def test_a_filter_of_a_hundred_indexers_is_not_cut() -> None:
    found = ab._filter({"id": 1, "indexers": [{"name": f"i{n}"} for n in range(100)]}, detail=False)
    assert (len(found.indexers), found.indexers_truncated) == (100, False)


@pytest.mark.parametrize(
    "text",
    [
        f"nick {HELD_MARK}bob refused",
        f"nick bob{HELD_MARK} refused",
        f"nick {HELD_MARK}bob{HELD_MARK} refused",
        f"nick {HELD_MARK}bob",
    ],
)
def test_a_short_network_value_beside_the_letters_of_the_held_mark_is_still_masked(
    text: str,
) -> None:
    # A stranger's text may hold the letters that stand for a removed value in the kind's own
    # passes. They are read as one more removed value, not as part of the word beside them.
    [found] = read_errors("network.error", [text], ["bob"])
    assert "bob" not in found
    assert HELD_MARK not in found
    assert REDACTED in found
