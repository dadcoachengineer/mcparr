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
from scenarios.proof import ID_KEY, NAME_KEYS, normal
from scenarios.questions import bare
from scenarios.world import World, build_world, busy_evening, crowded, nzbget_for_both

SNAPSHOTS = Path(__file__).parent / "snapshots"
DATE = re.compile(r"^\d{4}-\d{2}-\d{2}")
# A group that is only a state or a unit of the stack, not a thing, is left out of "shared".
MINIMUM, MAXIMUM = 100, 10_000_000
APP_LABELS = frozenset({"instance", "kind"})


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


def names_a_thing(key: str) -> bool:
    """A field that holds an id or a name: whatever its value, however small or alone, it counts.
    The apps of the world keep their ids apart, so a small id is not a coincidence. ``instance``
    and ``kind`` name the app that answers, not a thing it knows, and a bare ``id`` is the app's
    own row number: those are left out."""
    if key in APP_LABELS or key == "id":
        return False
    return key == "external_ids" or ID_KEY.search(key) is not None or key in NAME_KEYS


def telling(key: str, value: Any) -> str | None:
    """The comparable form of a leaf, or None when it tells nothing. A field of any other kind
    (a state, a size, a percent, a version) counts only for a whole number of 100 to 10 million
    or a text, and only when it has more than one value (see ``shared_groups``)."""
    if isinstance(value, bool) or value is None:
        return None
    if names_a_thing(key):
        if isinstance(value, int | float) and float(value).is_integer():
            return str(int(value))
        text = normal(value, as_id=True) if isinstance(value, str) else None
        return None if text is None or DATE.match(text) else text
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
    asked = [call for end in ends for call in end.calls(world)]
    # Tools that take an id or a name, either one: asked as an assistant would, by name.
    by_name: list[tuple[str, dict[str, Any]]] = [
        ("sonarr_item", {"instance": "tv", "title": "Paper", "episodes": True, "season": 2}),
        ("lidarr_item", {"instance": "music", "name": "Quiet", "albums": False}),
    ]
    return [*asked, *by_name]


# Where an assistant takes a required argument from: the field of an earlier answer. An argument
# that is not here is looked for under its own name in any answer (``rating_key``).
TAKES: dict[str, tuple[tuple[str, str], ...]] = {
    "title": (("radarr_item", "title"), ("sonarr_item", "title")),
    "container": (("docker_containers", "name"),),
    "section_id": (("plex_libraries", "section_id"),),
    "collection_id": (("emby_collections", "id"), ("jellyfin_collections", "id")),
}
# Tools no answer can feed, with the reason. A tool that is neither called nor here fails a test,
# and one that is here but gets called fails it too, so the list cannot go stale.
NOT_CALLED: dict[str, str] = {
    "emby_collection": "the world has no Emby collection to take an id from",
    "jellyfin_collection": "the world has no Jellyfin collection to take an id from",
    "plex_collection": "the world has no Plex collection to take a key from",
}
VALUES_PER_ARGUMENT = 3
ROUNDS = 3


def _found(answers: dict[str, list[dict[str, Any]]], field: str) -> list[Any]:
    """The values of a field in every answer, in the order the tools are sorted, once each."""
    seen: list[Any] = []
    for tool in sorted(answers):
        for data in answers[tool]:
            seen.extend(v for k, v in leaves(data) if k == field and not empty(v))
    return list(dict.fromkeys(seen))


def _taken(answers: dict[str, list[dict[str, Any]]], argument: str) -> list[Any]:
    sources = TAKES.get(argument, ())
    values: list[Any] = []
    for tool, field in sources:
        for data in answers.get(tool, []):
            values.extend(v for k, v in leaves(data) if k == field and not empty(v))
    if not sources:
        values = _found(answers, argument)
    return [bare(v) if isinstance(v, str) else v for v in dict.fromkeys(values)][
        :VALUES_PER_ARGUMENT
    ]


def chained_calls(
    specs: list[ToolSpec], answers: dict[str, list[dict[str, Any]]], asked: set[str]
) -> list[tuple[str, dict[str, Any]]]:
    """For each tool not asked yet whose required arguments the answers hold: one call for each
    value, as an assistant would make it. Any other argument is left out."""
    out: list[tuple[str, dict[str, Any]]] = []
    for spec in specs:
        needed: list[str] = list(spec.input_schema.get("required", []))
        if spec.name in asked or not needed:
            continue
        options = {name: _taken(answers, name) for name in needed if name != "instance"}
        if not all(options.values()):
            continue
        for number in range(max(len(v) for v in options.values())):
            args = {name: values[min(number, len(values) - 1)] for name, values in options.items()}
            out.extend((tool, {**args, **extra}) for tool, extra in _per_instance(spec))
    return out


async def read_everything(
    stack: Stack,
) -> tuple[dict[str, list[dict[str, Any]]], set[str]]:
    """Every tool, asked as far as the answers allow: the tools without required arguments and
    the ends of ``links.py`` first, then each tool whose arguments an answer holds."""
    answers: dict[str, list[dict[str, Any]]] = defaultdict(list)
    specs = sorted(stack.service.offered(), key=lambda s: s.name)
    asked: set[str] = set()
    calls = [*optional_calls(stack), *item_calls(stack.world)]
    async with stack.session():
        for _ in range(ROUNDS):
            if not calls:
                break
            replies = await asyncio.gather(*(stack.call(tool, **args) for tool, args in calls))
            asked.update(tool for tool, _ in calls)
            for reply in replies:
                if not reply.error:
                    answers[reply.tool].append(reply.data)
            calls = chained_calls(specs, answers, asked)
    return answers, {tool for tool in asked if answers.get(tool)}


def shared_groups(answers: dict[str, list[dict[str, Any]]]) -> list[str]:
    """Groups of ``tool.field`` that hold an equal telling value, one line for each group."""
    values: dict[tuple[str, str], set[str]] = defaultdict(set)
    for tool, replies in answers.items():
        for data in replies:
            for field, leaf in leaves(data):
                found = telling(field, leaf)
                if found is not None:
                    values[(tool, field)].add(found)
    holders: dict[str, set[tuple[str, str]]] = defaultdict(set)
    for node, held in values.items():
        if len(held) < 2 and not names_a_thing(node[1]):  # a lone state or version tells nothing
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
        answers, _ = asyncio.run(read_everything(stack))
    return shared_groups(answers), never_filled(answers)


def uncalled() -> tuple[list[str], list[str]]:
    """The tools the service offers that no call got an answer from, and the offered tools."""
    with tempfile.TemporaryDirectory() as folder:
        stack = Stack.build(Path(folder), busy_evening(nzbget_for_both(crowded(build_world()))))
        _, answered = asyncio.run(read_everything(stack))
        offered = sorted(s.name for s in stack.service.offered())
    return sorted(set(offered) - answered), offered


if __name__ == "__main__":  # pragma: no cover - prints the lists, or rewrites the snapshots
    import sys

    shared, holes = survey()
    if "--write" in sys.argv:
        SNAPSHOTS.mkdir(exist_ok=True)
        (SNAPSHOTS / "shared_fields.txt").write_text("\n".join(shared) + "\n")
        (SNAPSHOTS / "never_filled.txt").write_text("\n".join(holes) + "\n")
    else:
        sys.stdout.write("\n".join(shared) + "\n\n" + "\n".join(holes) + "\n")
