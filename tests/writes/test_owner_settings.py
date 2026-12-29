"""Each action names the settings of the owner that its plan or apply reads: that is what puts
their lists on Settings, Changes. Found by reading the code of every shipped action and of what it
calls, so an action that comes later is looked at with no list kept by hand."""

from __future__ import annotations

import ast
import inspect
import textwrap
from collections.abc import Callable
from typing import Any

import pytest

from mcparr.writes.shipped import ACTIONS
from mcparr.writes.spec import ActionSpec, OwnerSetting

# The calls of the context by which a plan or an apply reads a setting.
READS = {"tags": OwnerSetting.TAGS, "restarts": OwnerSetting.RESTARTS}


def _found(function: Callable[..., Any], name: str) -> Any:
    """What ``name`` stands for in the module of ``function``."""
    return function.__globals__.get(name)


def reads(*functions: Callable[..., Any]) -> frozenset[OwnerSetting]:
    """The settings that ``functions`` read: the calls of :data:`READS` in them and in every
    function and class of MCParr's (or of theirs) that they name, however far."""
    home = {function.__module__ for function in functions}
    waiting: list[Any] = list(functions)
    seen: set[Any] = set()
    found: set[OwnerSetting] = set()

    def followed(one: object) -> bool:
        if not (inspect.isfunction(one) or inspect.isclass(one)):
            return False
        module = one.__module__
        return module in home or module.startswith("mcparr.writes.actions.")

    while waiting:
        one = waiting.pop()
        if one in seen:
            continue
        seen.add(one)
        if inspect.isclass(one):
            # A dataclass writes methods of its own, from no file: there is nothing to read.
            waiting.extend(
                v
                for v in vars(one).values()
                if inspect.isfunction(v) and inspect.unwrap(v).__code__.co_filename != "<string>"
            )
        tree = ast.parse(textwrap.dedent(inspect.getsource(one)))
        for node in ast.walk(tree):
            called = node.func if isinstance(node, ast.Call) else None
            if isinstance(called, ast.Attribute) and called.attr in READS:
                found.add(READS[called.attr])
            if not inspect.isfunction(one):
                continue
            named: object = None
            if isinstance(node, ast.Name):
                named = _found(one, node.id)
            elif isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
                module = _found(one, node.value.id)
                if inspect.ismodule(module):
                    named = getattr(module, node.attr, None)
            if followed(named):
                waiting.append(named)
    return frozenset(found)


@pytest.mark.parametrize("action", ACTIONS, ids=lambda action: action.name)
def test_an_action_names_exactly_the_settings_it_reads(action: ActionSpec) -> None:
    assert action.owner_settings == reads(action.plan, action.apply)


def test_the_setting_of_the_tags_is_found_in_the_action_that_reads_it() -> None:
    by_name = {action.name: action for action in ACTIONS}
    change = by_name["qbittorrent_change_tags"]
    assert reads(change.plan) == {OwnerSetting.TAGS}
    assert reads(by_name["qbittorrent_set_category"].plan) == frozenset()


def _two_deep(context: Any) -> Any:
    return context.restarts("main")


def _one_deep(context: Any) -> Any:
    return _two_deep(context)


async def _plan(context: Any) -> Any:
    return context.tags("main"), _one_deep(context)


def test_a_setting_read_through_other_functions_is_found() -> None:
    assert reads(_plan) == {OwnerSetting.TAGS, OwnerSetting.RESTARTS}
