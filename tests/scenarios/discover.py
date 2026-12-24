"""Find the joins and the holes by reading every tool, not by knowing which fields to look at.

``links.py`` proves the joins somebody wrote down. This reads every tool of the made-up stack,
and lists two things, which ``test_discovery.py`` keeps in files under ``snapshots/``:

* **shared**: groups of fields (``tool.field``) of different tools that hold an equal value for
  something, like a rating key in Plex and in Tracearr. Any new field that holds a value another
  tool holds shows up as a changed line, whether or not a link names it.
* **never filled**: fields of a tool that are empty in every answer the world gets. A field that
  the made-up app does not send (so that nothing can be measured) shows up here when MCParr
  starts to read it.

Only values that tell something count: three characters or more, not a date, not a number below
100 or above 10 million (a count, a size, a stamp), and in a field that has more than one value
among the answers. Run ``PYTHONPATH=tests uv run python -m scenarios.discover`` to print both.
"""

from __future__ import annotations

import asyncio
import re
import tempfile
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from mcparr.tools.registry import ToolSpec
from scenarios import links
from scenarios.apps import ALL_APPS
from scenarios.harness import Stack
from scenarios.proof import normal
from scenarios.world import World, build_world, busy_evening, crowded, nzbget_for_both

SNAPSHOTS = Path(__file__).parent / "snapshots"
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}")
# A group that is only a state or a unit of the stack, not a thing, is left out of "shared".
MINIMUM, MAXIMUM = 100, 10_000_000


def leaves(node: Any, field: str = "") -> Iterator[tuple[str, Any]]:
    if isinstance(node, dict):
        for key, child in node.items():
            yield from leaves(child, key)
    elif isinstance(node, list):
        if not node:
            yield field, node
        for child in node:
            yield from leaves(child, field)
    else:
        yield field, node


def telling(value: Any) -> str | None:
    """The comparable form of a leaf, or None when it tells nothing."""
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int | float):
        whole = float(value).is_integer()
        if not whole or not MINIMUM <= value < MAXIMUM:
            return None
    text = normal(value, as_id=True)
    if text is None or DATE.match(text):
        return None
    return text


def empty(value: Any) -> bool:
    return value is None or value == "" or value == [] or value == {}


def optional_calls(stack: Stack) -> list[tuple[str, dict[str, Any]]]:
    """One call for each tool that needs no argument, for each instance of its kind."""
    out: list[tuple[str, dict[str, Any]]] = []
    for spec in sorted(stack.service.offered(), key=lambda s: s.name):
        if spec.input_schema.get("required"):
            continue
        out.extend(_per_instance(spec))
    return out


def _per_instance(spec: ToolSpec) -> list[tuple[str, dict[str, Any]]]:
    has_instance = "instance" in spec.input_schema.get("properties", {})
    limit = spec.input_schema.get("properties", {}).get("limit", {}).get("maximum")
    extra: dict[str, Any] = {} if limit is None else {"limit": limit}
    if not has_instance:
        return [(spec.name, extra)]
    names = [a.instance for a in ALL_APPS.values() if a.kind == spec.service]
    return [(spec.name, {"instance": n, **extra}) for n in names]


def item_calls(world: World) -> list[tuple[str, dict[str, Any]]]:
    """The tools that need an id, asked for what the world has (the ends of ``links.py``)."""
    ends = (
        links.PLEX_ITEM,
        links.JELLYFIN_ITEM,
        links.EMBY_ITEM,
        links.RADARR_HD,
        links.RADARR_UHD,
        links.SONARR,
        links.SEERR_LOOKUP,
        links.TDARR_BY_NAME,
    )
    return [call for end in ends for call in end.calls(world)]


async def read_everything(stack: Stack) -> dict[str, list[dict[str, Any]]]:
    answers: dict[str, list[dict[str, Any]]] = defaultdict(list)
    calls = [*optional_calls(stack), *item_calls(stack.world)]
    async with stack.session():
        replies = await asyncio.gather(*(stack.call(tool, **args) for tool, args in calls))
    for reply in replies:
        if not reply.error:
            answers[reply.tool].append(reply.data)
    return answers


def shared_groups(answers: dict[str, list[dict[str, Any]]]) -> list[str]:
    """Groups of ``tool.field`` that hold an equal telling value, one line for each group."""
    values: dict[tuple[str, str], set[str]] = defaultdict(set)
    for tool, replies in answers.items():
        for data in replies:
            for field, leaf in leaves(data):
                found = telling(leaf)
                if found is not None:
                    values[(tool, field)].add(found)
    holders: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for node, held in values.items():
        if len(held) < 2:  # a field with one value tells nothing apart
            continue
        for value in held:
            holders[value].add(node)
    parent: dict[tuple[str, str], tuple[str, str]] = {}

    def find(node: tuple[str, str]) -> tuple[str, str]:
        while parent.setdefault(node, node) != node:
            parent[node] = parent[parent[node]]
            node = parent[node]
        return node

    for nodes in holders.values():
        if len({tool for tool, _ in nodes}) < 2:
            continue
        ordered = sorted(nodes)
        for other in ordered[1:]:
            parent[find(other)] = find(ordered[0])
    groups: dict[tuple[str, str], set[str]] = defaultdict(set)
    for node in list(parent):
        groups[find(node)].add(f"{node[0]}.{node[1]}")
    lines = [
        " == ".join(sorted(g)) for g in groups.values() if len({n.split(".")[0] for n in g}) > 1
    ]
    return sorted(lines)


def never_filled(answers: dict[str, list[dict[str, Any]]]) -> list[str]:
    """Fields a tool returns that are empty in every answer the world gets."""
    filled: dict[tuple[str, str], bool] = {}
    for tool, replies in answers.items():
        for data in replies:
            for field, leaf in leaves(data):
                key = (tool, field)
                filled[key] = filled.get(key, False) or not empty(leaf)
    return sorted(f"{tool}.{field}" for (tool, field), full in filled.items() if not full)


def survey() -> tuple[list[str], list[str]]:
    """The shared groups and the never-filled fields of a world with long lists and live streams."""
    with tempfile.TemporaryDirectory() as folder:
        stack = Stack.build(Path(folder), busy_evening(nzbget_for_both(crowded(build_world()))))
        answers = asyncio.run(read_everything(stack))
    return shared_groups(answers), never_filled(answers)


if __name__ == "__main__":  # pragma: no cover - prints the lists, or rewrites the snapshots
    import sys

    shared, holes = survey()
    if "--write" in sys.argv:
        SNAPSHOTS.mkdir(exist_ok=True)
        (SNAPSHOTS / "shared_fields.txt").write_text("\n".join(shared) + "\n")
        (SNAPSHOTS / "never_filled.txt").write_text("\n".join(holes) + "\n")
    else:
        sys.stdout.write("\n".join(shared) + "\n\n" + "\n".join(holes) + "\n")
