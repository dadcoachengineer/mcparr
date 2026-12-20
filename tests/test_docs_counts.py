"""The README's tool and app counts match the code (#259)."""

import re
from pathlib import Path

from mcparr.kinds import KINDS

ROOT = Path(__file__).resolve().parent.parent
# stack_health and stack_find belong to no app: every server offers them.
STACK_TOOLS = 2
COUNTS = re.compile(r"MCParr has (\d+) tools across these (\d+) apps")


def test_the_readme_states_how_many_tools_and_apps_there_are() -> None:
    readme = (ROOT / "README.md").read_text(encoding="utf-8")
    found = COUNTS.search(" ".join(readme.split()))
    assert found, "the README no longer states its tool and app counts"
    tools, apps = (int(n) for n in found.groups())
    assert apps == len(KINDS)
    assert tools == sum(len(kind.tools) for kind in KINDS.values()) + STACK_TOOLS
