"""The tool and app counts the documents state match the code (#259)."""

from pathlib import Path

import pytest

from mcparr.config import Tools
from mcparr.kinds import KINDS
from mcparr.service import build_registry
from mcparr.tools.stack import StackSources
from sync_counts import PLACES, Place, expected_counts, find_stated

ROOT = Path(__file__).resolve().parent.parent
REGISTRY = build_registry(KINDS, StackSources(instances=tuple, kinds=KINDS, messages=list))


@pytest.mark.parametrize("place", PLACES, ids=[f"{p.path}: {p.pattern.pattern}" for p in PLACES])
def test_each_stated_count_matches_the_code(place: Place) -> None:
    counts = expected_counts()
    stated = find_stated(ROOT, place)
    assert stated, f"{place.path} no longer states its counts"
    for item in stated:
        assert item.value == counts[item.name], f"{item.path} states {item.name}"


def test_the_counts_come_from_the_registry() -> None:
    assert expected_counts()["apps"] == len(KINDS)
    assert expected_counts()["tools"] == len(REGISTRY.tools)


def test_a_server_with_no_apps_offers_the_three_stack_tools_the_readme_names() -> None:
    offered = {spec.name for spec in REGISTRY.offered(Tools(), lambda _kind: False)}
    assert offered == {"stack_health", "stack_find", "stack_timeline"}
    readme = " ".join((ROOT / "README.md").read_text(encoding="utf-8").split())
    assert "offers just `stack_health`, `stack_find` and `stack_timeline`" in readme
