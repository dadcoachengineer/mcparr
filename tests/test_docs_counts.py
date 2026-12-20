"""The tool and app counts the documents state match the code (#259)."""

import re
from pathlib import Path

import pytest

from mcparr.config import Tools
from mcparr.kinds import KINDS
from mcparr.service import build_registry
from mcparr.tools.stack import StackSources

ROOT = Path(__file__).resolve().parent.parent
REGISTRY = build_registry(KINDS, StackSources(instances=tuple, kinds=KINDS, messages=list))
README = ROOT / "README.md"
SITE = ROOT / "site" / "index.html"


def _text(doc: Path) -> str:
    """The document with its line breaks folded, so a count wrapped across lines still matches."""
    return " ".join(doc.read_text(encoding="utf-8").split())


@pytest.mark.parametrize(
    ("doc", "pattern"),
    [
        (README, r"MCParr has (?P<tools>\d+) tools across these (?P<apps>\d+) apps"),
        (SITE, r"(?P<apps>\d+) services, (?P<tools>\d+) tools"),
    ],
    ids=["README.md", "site/index.html"],
)
def test_the_stated_tool_and_app_counts_match_the_code(doc: Path, pattern: str) -> None:
    found = re.search(pattern, _text(doc))
    assert found, f"{doc.name} no longer states its tool and app counts"
    assert int(found["apps"]) == len(KINDS)
    assert int(found["tools"]) == len(REGISTRY.tools)


def test_the_readme_intro_names_the_app_count() -> None:
    assert f"MCP server for {len(KINDS)} apps" in _text(README)


def test_a_server_with_no_apps_offers_the_two_stack_tools_the_readme_names() -> None:
    offered = {spec.name for spec in REGISTRY.offered(Tools(), lambda _kind: False)}
    assert offered == {"stack_health", "stack_find"}
    assert "offers just `stack_health` and `stack_find`" in _text(README)
