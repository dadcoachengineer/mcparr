"""A filter that is ignored must show: see ``filters.py`` for the rule and its table."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from scenarios.discover import leaves
from scenarios.filters import FILTERS, STRUCTURE, UNJUDGED, Filter
from scenarios.harness import Stack
from scenarios.questions import bare
from scenarios.test_stress import named, properties, required, rows_of
from scenarios.world import build_world

pytestmark = pytest.mark.anyio
MOST_VALUES = 4


def _values(row: Any, name: str) -> list[Any]:
    return [v for k, v in leaves(row) if k == name]


def _same(found: Any, wanted: Any, *, contains: bool) -> bool:
    if isinstance(found, bool) or isinstance(wanted, bool):
        return found is wanted
    if isinstance(found, int | float) and isinstance(wanted, int | float):
        return found == wanted
    left, right = bare(found).casefold(), bare(wanted).casefold()
    return right in left if contains else left == right


def fits(f: Filter, stack: Stack, row: dict[str, Any], value: Any) -> bool:
    if f.fits is not None:
        return f.fits(stack.world, row, value)
    return any(_same(v, value, contains=f.contains) for v in _values(row, f.holds or f.argument))


def candidates(f: Filter, rows: list[dict[str, Any]]) -> list[Any]:
    if f.values is not None:
        return list(f.values)
    seen: list[Any] = []
    for row in rows:
        for found in _values(row, f.holds or f.argument):
            if found is None or found == [] or isinstance(found, dict):
                continue
            value = bare(found) if isinstance(found, str) else found
            if value not in seen:
                seen.append(value)
    return seen[:MOST_VALUES]


@pytest.fixture(params=FILTERS, ids=lambda f: f"{f.tool}.{f.argument}")
def case(request: pytest.FixtureRequest) -> Filter:
    return request.param  # type: ignore[no-any-return]


async def test_the_answer_with_a_filter_is_the_part_of_the_whole_that_fits(
    case: Filter, tmp_path: Path
) -> None:
    stack = Stack.build(tmp_path, case.world(build_world()))
    spec = next(s for s in stack.service.offered() if s.name == case.tool)
    limit = properties(spec).get("limit")
    base = {**named(spec), **case.arguments}
    if limit is not None:
        base["limit"] = limit.get("maximum", 100)
    async with stack.session():
        whole = await stack.call(case.tool, **base)
        assert not whole.error, whole.text[:300]
        rows = rows_of(whole.data)
        assert rows, f"{case.tool}: no entries to judge a filter by; give the world some"
        assert not whole.data.get("truncated"), f"{case.tool}: the whole answer is cut"
        wholes = {json.dumps(r, sort_keys=True) for r in rows}
        left_out = False
        values = candidates(case, rows)
        assert values, f"{case.tool}.{case.argument}: no value to try: nothing holds the field"
        for value in values:
            reply = await stack.call(case.tool, **base, **{case.argument: value})
            assert not reply.error, f"{case.argument}={value!r}: {reply.text[:300]}"
            got = rows_of(reply.data)
            where = f"{case.tool} {case.argument}={value!r}"
            assert all(json.dumps(r, sort_keys=True) in wholes for r in got), (
                f"{where}: an entry that the whole answer does not hold"
            )
            wrong = [r for r in got if not fits(case, stack, r, value)]
            assert not wrong, f"{where}: {len(wrong)} entries that do not fit, such as {wrong[0]}"
            should = [r for r in rows if fits(case, stack, r, value)]
            assert len(got) == len(should), f"{where}: {len(got)} entries, {len(should)} fit"
            left_out = left_out or len(should) < len(rows)
        assert left_out, (
            f"{case.tool}.{case.argument}: no value left anything out; change the world"
        )


def judged() -> set[tuple[str, str]]:
    return {(f.tool, f.argument) for f in FILTERS} | set(UNJUDGED)


async def test_every_argument_that_could_filter_is_judged_or_named_with_a_reason(
    tmp_path: Path,
) -> None:
    stack = Stack.build(tmp_path, build_world())
    unknown = sorted(
        f"{spec.name}.{name}"
        for spec in stack.service.offered()
        for name in properties(spec)
        if name not in STRUCTURE
        and name not in required(spec)
        and (spec.name, name) not in judged()
    )
    assert not unknown, f"add each to FILTERS, or to UNJUDGED with the reason: {unknown}"


def test_an_argument_is_judged_or_unjudged_not_both() -> None:
    both = {(f.tool, f.argument) for f in FILTERS} & set(UNJUDGED)
    assert not both, both


def test_each_reason_says_something() -> None:
    for key, reason in UNJUDGED.items():
        assert len(reason.split()) >= 4, f"{key}: say why in a sentence"


async def test_a_name_in_the_table_is_a_tool_with_that_argument(tmp_path: Path) -> None:
    stack = Stack.build(tmp_path, build_world())
    offered = {s.name: properties(s) for s in stack.service.offered()}
    for tool, argument in judged():
        assert argument in offered.get(tool, {}), f"{tool}.{argument} is not an argument"
