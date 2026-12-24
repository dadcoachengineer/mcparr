"""An id that one tool gives and another takes keeps its form: number or text, and its case.

``rating_key`` is a number in Plex and text in Tracearr; a Jellyfin id is hex in either case; a
section id is a whole number. A tool that takes an id from another tool's answer must take it as
it was given, and must not answer about another item for a changed form: it gives the same answer
or refuses, naming the argument.
"""

from __future__ import annotations

import asyncio
import json
import re
import tempfile
from pathlib import Path
from typing import Any

import pytest

from scenarios.discover import _found, read_everything, survey_worlds
from scenarios.harness import Reply, Stack, numbers_for_ids, steady_text

pytestmark = pytest.mark.anyio
ID_ARGUMENTS = ("rating_key", "item_id", "section_id", "footprint_id", "collection_id")


def forms(value: Any) -> dict[str, Any]:
    """The same id as a client could send it back."""
    made: dict[str, Any] = {"as given": value}
    if isinstance(value, int):
        made["as text"] = str(value)
    if isinstance(value, str):
        made["upper case"] = value.upper()
        made["lower case"] = value.lower()
        if value.isdigit():
            made["as a number"] = int(value)
    return made


async def test_an_id_from_an_answer_is_taken_back_in_every_form_or_refused_by_name(
    tmp_path: Path,
) -> None:
    stack = Stack.build(tmp_path, survey_worlds()[0])
    answers, _ = await read_everything(stack)
    specs = {s.name: s for s in stack.service.offered()}
    checked = 0
    async with stack.session():
        for tool, spec in sorted(specs.items()):
            for argument in ID_ARGUMENTS:
                if argument not in spec.input_schema.get("properties", {}):
                    continue
                found = _found(answers, argument)
                for value in found[:2]:
                    base = {"instance": _instance(spec.service), argument: value}
                    base = {k: v for k, v in base.items() if v is not None}
                    given = await stack.call(tool, **base)
                    if given.error:
                        continue  # an id of another app's item: the survey asks the right pairs
                    checked += 1
                    for label, form in forms(value).items():
                        again = await stack.call(tool, **{**base, argument: form})
                        where = f"{tool}.{argument} {label}: {form!r}"
                        if again.error:
                            assert argument in again.text, f"{where}: refused without naming it"
                        else:
                            assert plain_of(again, form) == plain_of(given, value), (
                                f"{where}: another answer than for {value!r}"
                            )
    assert checked >= 6, checked


def plain_of(reply: Reply, identifier: Any) -> str:
    """The answer with the id it was asked for taken out: it is echoed in the form it was given."""
    return re.sub(re.escape(str(identifier)), "<id>", steady_text(reply), flags=re.IGNORECASE)


def _instance(kind: str | None) -> str | None:
    from scenarios.apps import ALL_APPS

    return next((a.instance for a in ALL_APPS.values() if a.kind == kind), None)


def test_the_survey_runs_outside_a_loop() -> None:
    with tempfile.TemporaryDirectory() as folder:
        stack = Stack.build(Path(folder), survey_worlds()[0])
        answers, _ = asyncio.run(read_everything(stack))
    assert _found(answers, "rating_key"), "the survey found no rating key in any answer"


async def test_an_id_an_app_sends_as_a_number_comes_out_as_the_same_text(tmp_path: Path) -> None:
    """Plex, Seerr and Tracearr send a library key as text or as a number. Every answer of every
    tool is the same either way, so a client can pass an id from one tool to the next."""
    world = survey_worlds()[0]
    (tmp_path / "text").mkdir()
    (tmp_path / "number").mkdir()
    plain_stack = Stack.build(tmp_path / "text", world)
    numbered = Stack.build(tmp_path / "number", world)
    numbered.rewrite = numbers_for_ids
    before, _ = await read_everything(plain_stack)
    after, _ = await read_everything(numbered)
    differ = sorted(
        tool
        for tool in before
        if [_stable(a) for a in before[tool]] != [_stable(a) for a in after.get(tool, [])]
    )
    assert not differ, f"an id sent as a number changed the answer of: {differ}"
    assert _found(after, "rating_key"), "no rating key came out of the answers"


def _stable(data: dict[str, Any]) -> str:
    return re.sub(r'"installed_version":(null|"[^"]*")', "", json.dumps(data, sort_keys=True))
