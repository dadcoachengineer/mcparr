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
import difflib
import re
import tempfile
from collections import defaultdict
from collections.abc import Iterator
from pathlib import Path
from typing import Any

from mcparr.kinds import KINDS
from mcparr.tools.registry import ToolSpec
from scenarios import links
from scenarios.apps import ALL_APPS
from scenarios.harness import Reply, Stack
from scenarios.links import usenet_for_both
from scenarios.proof import ID_KEY, NAME_KEYS, normal
from scenarios.questions import bare
from scenarios.world import (
    World,
    album_searched,
    build_world,
    busy_evening,
    crowded,
    leaving_soon,
    nothing_downloads,
    nzbget_for_both,
    nzbget_history_filled,
    one_host_off,
    stalled_downloads,
    subtitles_missing,
    traced_title,
)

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
        # A list is a field of its own: empty, or full (``True``, which no comparison reads).
        yield field, node if not node else True
        for child in node:
            yield from leaves(child, field)
    else:
        yield field, node


def _closed(prop: Any, defs: dict[str, Any]) -> bool:
    """Whether a property of a tool's schema holds a word from a closed list: an enum (a Literal),
    alone, or maybe null, or a list of them."""
    if not isinstance(prop, dict):
        return False
    if "$ref" in prop:
        return _closed(defs.get(str(prop["$ref"]).rsplit("/", 1)[-1]), defs)
    if "enum" in prop or "const" in prop:
        return True
    if "items" in prop:
        return _closed(prop["items"], defs)
    options = [o for o in prop.get("anyOf", []) if o.get("type") != "null"]
    return bool(options) and all(_closed(o, defs) for o in options)


def closed_fields(tool: str) -> frozenset[str]:
    """The fields of a tool's answer that hold a word from a closed list (``standing``,
    ``not_moving_because``), by the name the survey gives them. Such a word is the same in every
    tool that uses the list, and tells nothing about which thing it belongs to: it is a state,
    never an id. A name counts only if every field of that name in the tool's answer is closed."""
    spec = next(s for kind in KINDS.values() for s in kind.tools if s.name == tool)
    schema = dict(spec.output_schema)
    defs = dict(schema.get("$defs", {}))
    seen: dict[str, bool] = {}
    for model in (schema, *defs.values()):
        for name, prop in model.get("properties", {}).items():
            seen[name] = seen.get(name, True) and _closed(prop, defs)
    return frozenset(name for name, closed in seen.items() if closed)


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
    if (
        not has_instance or spec.service == "stack"
    ):  # stack_health narrows to one; it is asked whole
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
    stack: Stack, kept: list[Reply] | None = None
) -> tuple[dict[str, list[dict[str, Any]]], set[str]]:
    """Every tool, asked as far as the answers allow: the tools without required arguments and
    the ends of ``links.py`` first, then each tool whose arguments an answer holds. Every reply
    is also added to ``kept``, with its text, if that is given."""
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
                if kept is not None:
                    kept.append(reply)
                if not reply.error:
                    answers[reply.tool].append(reply.data)
            calls = chained_calls(specs, answers, asked)
    return answers, {tool for tool in asked if answers.get(tool)}


OFFERED = frozenset(spec.name for kind in KINDS.values() for spec in kind.tools)


def shared_groups(answers: dict[str, list[dict[str, Any]]]) -> list[str]:
    """Groups of ``tool.field`` that hold an equal telling value, one line for each group."""
    values: dict[tuple[str, str], set[str]] = defaultdict(set)
    for tool, replies in answers.items():
        closed = closed_fields(tool) if tool in OFFERED else frozenset()
        for data in replies:
            for field, leaf in leaves(data):
                found = telling(field, leaf)
                if found is not None and field not in closed:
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


def survey_worlds() -> list[World]:
    """Worlds that together hold one of everything: live streams and a job in NZBGet, jobs in
    SABnzbd and Lidarr, torrents that stall. Each has long lists."""
    return [
        traced_title(nzbget_history_filled(busy_evening(nzbget_for_both(crowded(build_world()))))),
        leaving_soon(subtitles_missing(album_searched(usenet_for_both(crowded(build_world()))))),
        nothing_downloads(one_host_off(stalled_downloads(crowded(build_world())))),
    ]


def merged(worlds: list[World]) -> tuple[dict[str, list[dict[str, Any]]], set[str], list[str]]:
    """The answers of every world, side by side, the tools that got one, and all tools offered."""
    answers: dict[str, list[dict[str, Any]]] = defaultdict(list)
    answered: set[str] = set()
    offered: list[str] = []
    for world in worlds:
        with tempfile.TemporaryDirectory() as folder:
            stack = Stack.build(Path(folder), world)
            got, tools = asyncio.run(read_everything(stack))
            offered = sorted(s.name for s in stack.service.offered())
        for tool, replies in got.items():
            answers[tool].extend(replies)
        answered |= tools
    return answers, answered, offered


type Survey = tuple[dict[str, list[dict[str, Any]]], set[str], list[str]]


def survey(read: Survey | None = None) -> tuple[list[str], list[str]]:
    """The shared groups and the never-filled fields of the worlds (``read`` if already read)."""
    answers, _, _ = read or merged(survey_worlds())
    return shared_groups(answers), never_filled(answers)


def uncalled(read: Survey | None = None) -> tuple[list[str], list[str]]:
    """The tools the service offers that no call got an answer from, and the offered tools."""
    _, answered, offered = read or merged(survey_worlds())
    return sorted(set(offered) - answered), offered


def fake_file(tool: str) -> str:
    """The file of the made-up app that answers for a tool, as a path from the repository."""
    kind = tool.split("_")[0]
    for app in ALL_APPS.values():
        if app.kind == kind:
            made = app.serve(build_world())
            module = getattr(getattr(made, "func", None), "__module__", None)
            module = module or app.serve.__module__
            return f"tests/scenarios/{module.rsplit('.', 1)[-1]}.py"
    return "tests/scenarios/apps.py"


def _fields_of(lines: list[str]) -> set[str]:
    return {name for line in lines for name in line.split(" == ")}


def describe(name: str, now: list[str]) -> str:
    """What changed in a list since it was kept, in words that say what to do, in order."""
    kept = (SNAPSHOTS / name).read_text().splitlines()
    new_lines = [x for x in now if x not in kept]
    old_lines = [x for x in kept if x not in now]
    steps: list[str] = []
    if name == "shared_fields.txt":
        added = sorted(_fields_of(new_lines) - _fields_of(old_lines))
        gone = sorted(_fields_of(old_lines) - _fields_of(new_lines))
        for line in new_lines:
            steps.append(f"  new or changed group: {line}")
        if added:
            steps.insert(0, f"New fields that hold a value another tool holds: {', '.join(added)}.")
        if gone:
            steps.insert(0, f"Fields that no longer share a value: {', '.join(gone)}.")
        steps.append(
            "1. Is it a join an assistant could use? Then add a Link in tests/scenarios/links.py "
            "(its table is docs/testing-questions.md: rewrite it with `python -m scenarios.links`)."
            " If it is a coincidence, change the world so that the ids differ."
        )
    else:
        fresh = sorted(_fields_of(new_lines) - _fields_of(old_lines))
        filled = sorted(_fields_of(old_lines) - _fields_of(new_lines))
        if fresh:
            steps.append(f"New fields that no made-up app sends: {', '.join(fresh)}.")
            files = sorted({fake_file(f.split(".")[0]) for f in fresh})
            steps.append(
                f"1. Make the made-up app send them ({', '.join(files)}), unless the world has no "
                "value for them. A field no question needs may stay listed."
            )
        if filled:
            steps.append(f"Fields that are filled now, so that links can measure them: {filled}.")
            steps.append("1. Check that a Link or a question uses them where they should join.")
    steps.append(f"2. Only then write the new list: {HOW}")
    return "\n".join(steps)


HOW = "PYTHONPATH=tests uv run python -m scenarios.discover --write"


if __name__ == "__main__":  # pragma: no cover - prints the lists, or rewrites the snapshots
    import sys

    shared, holes = survey()
    if "--write" in sys.argv:
        SNAPSHOTS.mkdir(exist_ok=True)
        for file, now in (("shared_fields.txt", shared), ("never_filled.txt", holes)):
            before = (
                (SNAPSHOTS / file).read_text().splitlines() if (SNAPSHOTS / file).is_file() else []
            )
            if before != now:
                sys.stdout.write(f"{file} changed:\n")
                sys.stdout.write(
                    "\n".join(difflib.unified_diff(before, now, "kept", "now", lineterm="", n=0))
                )
                sys.stdout.write("\n")
            (SNAPSHOTS / file).write_text("\n".join(now) + "\n")
    else:
        sys.stdout.write("\n".join(shared) + "\n\n" + "\n".join(holes) + "\n")
