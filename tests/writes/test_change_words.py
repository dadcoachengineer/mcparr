"""The words a change's fields have in what a person or an assistant reads: the question, the
preview, the answer, what was read back and the Journal's plan."""

from __future__ import annotations

import ast
import inspect
import re
import sys
from collections.abc import Iterator
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from mcparr.writes import shipped
from mcparr.writes.actions import arr, docker
from mcparr.writes.classes import Confirmer
from mcparr.writes.confirm import Confirms, _of
from mcparr.writes.elicit import build_prompt
from mcparr.writes.preview import _line, plan_words
from mcparr.writes.spec import Change, Plan, Target
from mcparr.writes.words import FIELDS, read
from writes.action_fixtures import action
from writes.arr_rig import CLIENT_NAME, ArrRig, switches
from writes.confirm_rig import confirmed
from writes.person_rig import Person, serving
from writes.preview_rig import Rig, code_of, said
from writes.test_action_arr_whole import CASES
from writes.test_docker_restart_server import ARGUMENTS, TOOL, fake, server  # noqa: F401

pytestmark = pytest.mark.anyio

BY_TOOL = {case.tool: case for case in CASES}


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def _strings(node: ast.AST) -> Iterator[str]:
    """The strings that ``node`` can be: one, or one of an ``a if c else b``."""
    if isinstance(node, ast.Constant) and isinstance(node.value, str):
        yield node.value
    elif isinstance(node, ast.IfExp):
        yield from _strings(node.body)
        yield from _strings(node.orelse)


def _fields(source: str, public: set[str]) -> set[str]:
    """Every name that a ``Change(...)`` of ``source`` can be given. A name held in a variable is
    every string the module binds to it; one that cannot be read at all fails."""
    tree = ast.parse(source)
    bound: dict[str, set[str]] = {}
    for node in ast.walk(tree):
        match node:
            case ast.Assign(targets=[ast.Name(id=name)], value=value):
                bound.setdefault(name, set()).update(_strings(value))
            # for field, sent, got in (("id", ...), (app.public_key, ...))
            case ast.comprehension(
                target=ast.Tuple(elts=[ast.Name(id=name), *_]), iter=ast.Tuple(elts=rows)
            ):
                for row in rows:
                    assert isinstance(row, ast.Tuple), ast.unparse(row)
                    first = row.elts[0]
                    if isinstance(first, ast.Attribute) and first.attr == "public_key":
                        bound.setdefault(name, set()).update(public)
                    else:
                        bound.setdefault(name, set()).update(_strings(first))
    found: set[str] = set()
    for node in ast.walk(tree):
        match node:
            case ast.Call(func=ast.Name(id="Change"), args=[first, *_]):
                names = set(_strings(first))
                if isinstance(first, ast.Name):
                    names = bound.get(first.id, set())
                assert names, f"a field that cannot be read: {ast.unparse(node)}"
                found |= names
            case ast.Call(func=ast.Name(id="Change")):
                raise AssertionError(f"a field that cannot be read: {ast.unparse(node)}")
    return found


def _registry_fields() -> set[str]:
    modules = {sys.modules[spec.plan.__module__] for spec in shipped.ACTIONS} | {arr}
    public = {
        found
        for module in modules
        for found in re.findall(r'public_key="(\w+)"', inspect.getsource(module))
    }
    assert public
    return set().union(*(_fields(inspect.getsource(module), public) for module in modules))


def test_every_field_an_action_can_name_has_words() -> None:
    fields = _registry_fields()
    assert {"tags_to_add", "asked_tags_off_the_item", "tag_exists", "tvdbId"} <= fields
    assert fields <= set(FIELDS), f"no words for {sorted(fields - set(FIELDS))}"
    for name, words in FIELDS.items():
        assert "_" not in f"{words.name}{words.yes}{words.no}", name


@pytest.mark.parametrize(
    ("old", "new"), [("a", "b"), (None, "b"), (None, ("b",)), (("a",), ("b",)), (False, True)]
)
def test_no_internal_name_reaches_a_text(old: Any, new: Any) -> None:
    for name in sorted(_registry_fields()):
        made = Plan(Target("tvdb:1", "A made-up series"), (Change(name, old, new),), {})
        question = build_prompt(
            instance="main",
            action=action(confirmer=Confirmer.PERSON),
            plan=made,
            mask=lambda text: text,
        )
        before, after = (list(one) if isinstance(one, tuple) else one for one in (old, new))
        texts = [
            question,
            plan_words(made),
            _line(name, before, after),
            _of(name, before, after, made=True),
            _of(name, before, after, made=False),
            read(name, before, after, "b"),
            read(name, before, after, "b", "a"),
        ]
        for text in texts:
            assert "_" not in text, (name, text)
            assert not re.search(r"\b(tvdbId|tmdbId|foreignArtistId)\b", text), (name, text)


def test_a_plural_field_reads_as_plural() -> None:
    made = Plan(Target("1", "A made-up torrent"), (Change("tags", ("a",), ("b",)),), {})
    question = build_prompt(
        instance="main",
        action=action(confirmer=Confirmer.PERSON),
        plan=made,
        mask=lambda text: text,
    )
    assert "Tags go from <<a>> to <<b>>." in question
    assert read("tags", ("a",), ("b",), "b", "a") == "tags are b, not a"
    assert read("category", "a", "b", "b") == "category is b"


@pytest.mark.parametrize(
    ("name", "ahead", "done"),
    [
        ("tags_to_add", "tags to add", "tags added"),
        ("tags_to_remove", "tags to remove", "tags removed"),
    ],
)
def test_a_tag_change_that_was_made_is_not_worded_as_one_to_come(
    name: str, ahead: str, done: str
) -> None:
    assert _of(name, None, ["b"], made=True) == f"{done}: b"
    assert _of(name, None, ["b"], made=False) == f"{ahead}: b"


def test_a_hidden_name_is_still_looked_for_in_the_fields_name_alone() -> None:
    """The internal name is what is masked, as before: a word MCParr adds to it is its own."""
    made = Plan(Target("1", "Made Up"), (Change("tags_to_add", None, ("b",)),), {})

    def question(hidden: str) -> str:
        return build_prompt(
            instance="main",
            action=action(confirmer=Confirmer.PERSON),
            plan=made,
            mask=lambda text: text.replace(hidden, "[REDACTED]"),
        )

    assert "[REDACTED] to add: <<b>>." in question("tags")
    assert "Tags to add: <<b>>." in question("tags to add")


def test_a_change_after_a_bare_one_is_still_in_the_question() -> None:
    changes = (Change("restarted", False, True), Change("tags", ("a",), ("b",)))
    question = build_prompt(
        instance="main",
        action=action(confirmer=Confirmer.PERSON),
        plan=Plan(Target("1", "x"), changes, {}),
        mask=lambda text: text,
    )
    assert "Tags go from <<a>> to <<b>>." in question


def test_nothing_before_reads_as_none_in_the_journals_plan() -> None:
    made = Plan(Target("1", "x"), (Change("category", None, "rig"),), {})
    assert plan_words(made) == "category: none to rig"


async def test_a_new_tag_is_said_as_made(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    case = BY_TOOL["sonarr_create_tag"]
    rig = ArrRig(tmp_path, monkeypatch, writes=switches(confirmers=None))
    who = Person()
    async with serving(rig) as s, s.client(who, name=CLIENT_NAME) as c:  # type: ignore[arg-type]
        done = await c.call_tool(case.tool, case.arguments)
    value = "<<untrusted:sonarr.value>>made-up-4k<</>>"
    (question,) = who.asked
    assert "New tag: <<made-up-4k>>." in question, question
    assert done.structured_content is not None
    assert done.structured_content["message"].endswith(f": new tag: {value}.")
    assert {row["plan"] for row in rig.rows() if row["plan"]} == {"new tag: made-up-4k"}
    text = "\n".join(block.text for block in done.content if block.type == "text")
    assert f"New tag: {value}." in text
    assert f"after the change: tag is {value}." in text
    assert "(nothing)" not in f"{question}{text}"


async def test_a_repeat_of_a_tag_change_keeps_its_target_and_changes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The stored ``field`` is not in the words of the text, and is not asked to be."""
    case = BY_TOOL["sonarr_change_tags"]
    rig = ArrRig(tmp_path, monkeypatch)
    async with rig.running() as c:
        first = await c.call(case.arguments, name=case.tool)
        sent = {**case.arguments, "confirm_token": code_of(first)}
        done = await c.call(sent, name=case.tool)
        again = await c.call(sent, name=case.tool)
    repeated = again["structuredContent"]
    assert repeated["replayed"] is True
    assert repeated["changes"] == done["structuredContent"]["changes"]
    assert repeated["changes"][0]["field"] == "tags_to_add"
    assert repeated["target"] == done["structuredContent"]["target"]
    assert "tags_to_add" not in said(again)
    assert "tags added: " in repeated["message"]


def test_a_repeat_drops_the_changes_where_a_fields_name_would_be_masked() -> None:
    def shown_again(hidden: str) -> Any:
        mask = lambda text, **_: text.replace(hidden, "[REDACTED]")  # noqa: E731
        owner: Any = SimpleNamespace(_service=SimpleNamespace(mask=mask))
        return Confirms._shown_again(
            owner, {"changes": [{"field": "tags_to_add", "old": None}]}, "[REDACTED]"
        )

    assert shown_again("nowhere") == {"changes": [{"field": "tags_to_add", "old": None}]}
    assert shown_again("tags") is None


async def test_a_restart_is_not_said_twice(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fake: Any,  # noqa: F811
) -> None:
    rig: Rig = server(tmp_path, monkeypatch)
    async with rig.running() as c:
        first = await c.call(ARGUMENTS, name=TOOL)
        done = await c.call(confirmed(code_of(first), ARGUMENTS), name=TOOL)
        again = await c.call(confirmed(code_of(first), ARGUMENTS), name=TOOL)
    for text in (said(first), said(done), said(again)):
        assert not re.search(r"Change:|restarted from", text), text
    assert done["structuredContent"]["message"].endswith(": restarted.")
    assert again["structuredContent"]["message"].endswith(": restarted.")
    assert done["structuredContent"]["changes"] == [
        {"field": "restarted", "old": False, "new": True}
    ]
    assert again["structuredContent"]["changes"] == done["structuredContent"]["changes"]
    assert "after the change: it shows a restart." in said(done)
    assert {row["plan"] for row in rig.rows() if row["plan"]} == {"restart"}


def test_a_restarts_question_leaves_out_the_change() -> None:
    facts = {"name": "box", "id": "c" * 64, "started": "2030-01-01T00:00:00Z", "stop": None}
    made = Plan(Target("container:box", "box"), (Change("restarted", False, True),), facts)
    question = build_prompt(
        instance="main", action=docker.RESTART_CONTAINER, plan=made, mask=lambda text: text
    )
    assert question.startswith("Restart <<box>> in Docker (main)? The container is stopped")
    assert "Restarted" not in question
    assert _of("restarted", False, True, made=False) == "restart"
