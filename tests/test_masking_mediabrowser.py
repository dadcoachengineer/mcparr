"""Every ``text()`` field of the module Jellyfin and Emby share is masked, for each of the two.

``mediabrowser.py`` names the service by its dialect (``text(d.kind, "item.title", ...)``), so the
per-module corpus checks that read a ``KIND`` constant do not see it. This is its own table: each
field has a call whose answer holds hostile text in that field, and a field added to the module
without a case here fails the first test (#333).
"""

from __future__ import annotations

import importlib.util
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import masking_coverage
import pytest
from kind_harness import call, dumped

from mcparr.kinds import mediabrowser
from mcparr.kinds.base import ServiceKind
from mcparr.kinds.emby import EMBY
from mcparr.kinds.jellyfin import JELLYFIN
from mcparr.safety.redact import HeldSecrets, holding

pytestmark = pytest.mark.anyio

KEY = "Zq9-fake-key-0000"
HOSTILE = f"srv 192.0.2.50 mail amy@example.com user jsmith key {KEY} path /mnt/media/tv"
HELD = HeldSecrets((KEY, "jsmith"), user_names=("jsmith",))


@dataclass(frozen=True)
class Side:
    """What differs between the two: the kind, the path prefix, how an id and a user look."""

    kind: ServiceKind
    prefix: str
    item: str
    user: object

    def path(self, tail: str) -> str:
        return f"{self.prefix}{tail}"


SIDES = (
    Side(JELLYFIN, "", "a" * 32, "f" * 32),
    Side(EMBY, "/emby", "5", 12),
)


def _movie(side: Side, **fields: Any) -> dict[str, Any]:
    return {"Id": side.item, "Type": "Movie", "Name": "Film", **fields}


def _items(rows: list[dict[str, Any]]) -> dict[str, Any]:
    return {"Items": rows, "TotalRecordCount": len(rows)}


@dataclass(frozen=True)
class Case:
    field: str
    tool: str
    arguments: dict[str, Any]
    answers: Callable[[Side, str], dict[str, Any]]


def _libraries(side: Side, text: str) -> dict[str, Any]:
    folder = {"Name": text, "CollectionType": "movies", "ItemId": side.item}
    if side.prefix:
        return {side.path("/Library/VirtualFolders/Query"): _items([folder])}
    return {"/Library/VirtualFolders": [folder]}


def _recent(**fields: Any) -> Callable[[Side, str], dict[str, Any]]:
    def build(side: Side, text: str) -> dict[str, Any]:
        row = _movie(side, **{k: text if v is None else v for k, v in fields.items()})
        return {side.path("/Items"): _items([row])}

    return build


def _episode_show(side: Side, text: str) -> dict[str, Any]:
    row = _movie(side, Type="Episode", SeriesName=text, ParentIndexNumber=1, IndexNumber=2)
    return {side.path("/Items"): _items([row])}


def _collections(side: Side, text: str) -> dict[str, Any]:
    box = {"Id": side.item, "Type": "BoxSet", "Name": text, "ChildCount": 1}
    return {side.path("/Items"): _items([box])}


def _sessions(**fields: Any) -> Callable[[Side, str], dict[str, Any]]:
    def build(side: Side, text: str) -> dict[str, Any]:
        entry = {
            "NowPlayingItem": _movie(side),
            "PlayState": {"IsPaused": False},
            "UserName": "viewer",
            "Client": "app",
        }
        entry.update({k: text for k in fields})
        return {side.path("/Sessions"): [entry]}

    return build


def _history(side: Side, text: str) -> dict[str, Any]:
    entry = {
        "Id": 1,
        "Type": "playback.stop" if side.prefix else "VideoPlaybackStopped",
        "Date": "2025-12-16T18:00:00Z",
        "UserId": side.user,
        "ItemId": side.item,
    }
    log = _items([entry])
    if side.prefix:
        return {
            side.path("/System/ActivityLog/Entries"): log,
            "/emby/Users/12": {"Name": text},
            "/emby/Items": _items([_movie(side)]),
        }
    return {
        "/System/ActivityLog/Entries": log,
        "/Users": [{"Id": side.user, "Name": text}],
        "/Items": _items([_movie(side)]),
    }


def _tasks(**fields: Any) -> Callable[[Side, str], dict[str, Any]]:
    def build(side: Side, text: str) -> dict[str, Any]:
        task = {"Name": "task", "Key": "k", "Category": "c", "State": "Idle"}
        task.update({k: text for k in fields})
        return {side.path("/ScheduledTasks"): [task]}

    return build


CASES = (
    Case("library.title", "libraries", {}, _libraries),
    Case("item.title", "recent", {}, _recent(Name=None)),
    Case("item.show", "recent", {}, _episode_show),
    Case("collection.title", "collections", {}, _collections),
    Case("session.user", "sessions", {}, _sessions(UserName=1)),
    Case("session.product", "sessions", {}, _sessions(Client=1)),
    Case("session.device", "sessions", {}, _sessions(DeviceName=1)),
    Case("play.user", "history", {}, _history),
    Case("task.name", "tasks", {}, _tasks(Name=1)),
    Case("task.category", "tasks", {}, _tasks(Category=1)),
)


def test_every_text_field_of_the_shared_module_has_a_case() -> None:
    assert masking_coverage.called_fields(mediabrowser) == {c.field for c in CASES}


@pytest.mark.parametrize("case", CASES, ids=lambda case: case.field)
@pytest.mark.parametrize("side", SIDES, ids=lambda side: side.kind.name)
async def test_a_hostile_text_in_the_field_is_masked(case: Case, side: Side) -> None:
    with holding(HELD):
        output, _ = await call(
            side.kind,
            f"{side.kind.name}_{case.tool}",
            case.answers(side, HOSTILE),
            case.arguments,
        )
    shown = dumped(output)
    assert "[REDACTED-IP]" in shown
    assert "[REDACTED-EMAIL]" in shown
    for leaked in ("192.0.2.50", "amy@example.com", KEY, "jsmith"):
        assert leaked not in shown, leaked
    assert f"<<untrusted:{side.kind.name}.{case.field}>>" in shown


def test_only_the_shared_module_may_name_its_service_by_its_dialect(tmp_path: Path) -> None:
    """``d.kind`` is the module's own service in ``mediabrowser`` and another service anywhere
    else: the check that finds a call for another service is not loosened for any other kind."""
    assert masking_coverage.calls_for_another(mediabrowser) == set()
    other = tmp_path / "not_shared.py"
    other.write_text("def f(d):\n    return text(d.kind, 'x.y', 1)\n", encoding="utf-8")
    spec = importlib.util.spec_from_file_location("not_shared", other)
    assert spec is not None
    assert spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert masking_coverage.calls_for_another(module) == {"x.y"}
