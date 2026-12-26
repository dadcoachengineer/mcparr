"""stack_timeline names what two looks at a Docker say was removed (#623): a look keeps keyed
codes and nothing readable, names are held in memory only, and nothing is said of a removal
unless both lists are whole and surely of the same Docker."""

from __future__ import annotations

import hashlib
import sqlite3
from collections.abc import Callable, Iterator
from dataclasses import replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from kind_harness import TEST_SECRET, FakeContext
from test_kind_docker import summary

from mcparr import download_code, person_code, seen_names, snapshots
from mcparr.config import Instance, ToolDefault, Tools
from mcparr.db import Database
from mcparr.kinds import KINDS
from mcparr.kinds.kuma import KUMA
from mcparr.outbound.client import ServiceClient
from mcparr.safety.redact import HeldSecrets, holding
from mcparr.service import allowed_for
from mcparr.snapshots import Snapshots
from mcparr.tools import stack as stack_module
from mcparr.tools import timeline as tl
from mcparr.tools.stack import StackSources, stack_health_tool
from mcparr.tools.timeline import StackTimeline, stack_timeline_tool

pytestmark = pytest.mark.anyio

HOUR = 3600.0
T0 = 1_798_000_000.0
LATER = T0 + 7 * HOUR
URL = "http://192.0.2.5:2375"
KEPT = "zzqx-proxy"
GONE = "zzqx-bazarr"


@pytest.fixture
def db(tmp_path: Path) -> Database:
    return Database(tmp_path / "mcparr.db")


@pytest.fixture(autouse=True)
def forgotten() -> Iterator[None]:
    seen_names.clear()
    yield
    seen_names.clear()


def ident(seed: str) -> str:
    return hashlib.sha256(f"fixture {seed}".encode()).hexdigest()


def box(name: str, made: str = "") -> dict[str, Any]:
    """A listed container; ``made`` gives the same name another id."""
    return summary(name, "running", Id=ident(made or name), Status="Up 3 weeks")


BOTH = [box(KEPT), box(GONE)]


def docker_world(listed: Any, *, version: int = 200) -> Any:
    def answer(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if path == "/version":
            return httpx.Response(version, json={"Version": "27.0.0", "ApiVersion": "1.47"})
        if path == "/containers/json":
            if isinstance(listed, int):
                return httpx.Response(listed)
            return httpx.Response(200, json=listed)
        return httpx.Response(404)

    return {"/version": answer, "/containers/json": answer}


class Allowed(FakeContext):
    """One client for the Docker, holding what the server gives this tool (``allowed_for``)."""

    def __init__(self, spec: Any, kinds: Any, answers: Any) -> None:
        super().__init__(KUMA, spec, {}, instances=())
        self.spec, self.kinds = spec, kinds
        self.answers: dict[str, Callable[[httpx.Request], httpx.Response]] = answers

    def instances(self, kind: str) -> list[str]:
        return ["host"] if kind == "docker" else []

    def options(self, instance: str) -> Any:
        return self.kinds["docker"].schema.options()

    def client(self, instance: str) -> ServiceClient:
        kind = self.kinds["docker"]

        def handle(request: httpx.Request) -> httpx.Response:
            self.read_from.append((instance, request))
            return self.answers[request.url.path](request)

        return ServiceClient(
            instance,
            URL,
            kind.narrowed(allowed_for(self.spec, self.kinds)["docker"]),
            transport=httpx.MockTransport(handle),
        )


async def call(
    db: Database | None,
    listed: Any,
    *,
    at: float,
    tool: str = "stack_timeline",
    url: str = URL,
    secret: bytes = TEST_SECRET,
    tools: Tools | None = None,
    version: int = 200,
    kinds: Any = KINDS,
) -> tuple[Any, FakeContext]:
    instances = [Instance(kind="docker", name="host", url=url)]
    store = Snapshots(db, clock=lambda: at) if db is not None else None
    sources = StackSources(
        lambda: instances,
        kinds,
        list,
        lambda: None,
        tools=lambda: tools or Tools(),
        snapshots=lambda: store,
    )
    if tool == "stack_health":
        spec = stack_health_tool(sources)
        given: dict[str, Any] = {}
    else:
        spec = stack_timeline_tool(sources, clock=lambda: datetime.fromtimestamp(at, tz=UTC))
        given = {"since": "6h"}
    context = Allowed(spec, kinds, docker_world(listed, version=version))
    arguments = spec.input_model.model_validate(given)
    with (
        download_code.deriving(secret),
        person_code.deriving(secret),
        snapshots.deriving(secret),
    ):
        output = await spec.run(context, arguments)
    return output, context


async def two_looks(db: Database, before: Any, after: Any, **second: Any) -> StackTimeline:
    await call(db, before, at=T0)
    output, _ = await call(db, after, at=LATER, **second)
    assert isinstance(output, StackTimeline)
    assert output.text()
    return output


def kept_bytes(db: Database) -> bytes:
    return b"".join(
        p.read_bytes() for p in db.path.parent.iterdir() if p.name.startswith("mcparr.db")
    )


def stored(db: Database) -> list[str | None]:
    with sqlite3.connect(db.path) as conn:
        rows = conn.execute("SELECT containers FROM app_snapshot ORDER BY taken").fetchall()
    return [row[0] for row in rows]


async def test_a_removed_container_is_named_and_dated_between_the_two_looks(
    db: Database,
) -> None:
    output = await two_looks(db, BOTH, [box(KEPT)])
    (removed,) = output.removed_containers
    assert (removed.instance, removed.count, removed.names_unknown) == ("host", 1, 0)
    assert [GONE in n for n in removed.names] == [True]
    assert (removed.earlier, removed.later) == (
        tl._iso(datetime.fromtimestamp(T0, tz=UTC)),
        tl._iso(datetime.fromtimestamp(LATER, tz=UTC)),
    )
    line = next(s for s in output.text().split("\n") if s.startswith("docker host: 1 container"))
    assert "removed between" in line
    assert GONE in line
    assert tl.REMOVED_LIMITS in output.own_notes()
    assert tl.REMOVED_UNSEEN not in output.own_notes()


async def test_after_a_restart_only_the_number_is_given(db: Database) -> None:
    await call(db, BOTH, at=T0)
    seen_names.clear()  # what a restart does
    output, _ = await call(db, [box(KEPT)], at=LATER)
    (removed,) = output.removed_containers
    assert (removed.count, removed.names, removed.names_unknown) == (1, [], 1)
    assert "names aren't known" in output.text()
    assert GONE not in output.text() + output.model_dump_json()


async def test_a_look_keeps_codes_and_nothing_readable(db: Database) -> None:
    name = "zzqx-held-name"
    with holding(HeldSecrets([name])):
        await two_looks(db, [box(name), box(GONE)], [box(name)])
    first, last = stored(db)
    assert len((first or "").split()) == 2
    assert len((last or "").split()) == 1
    seen = kept_bytes(db)
    for value in (name, GONE, ident(name)[:12], ident(GONE)[:12], "REDACTED", "example/app"):
        assert value.encode() not in seen, value


async def test_a_name_is_masked_by_the_rules_of_the_moment_it_is_reported(db: Database) -> None:
    await call(db, BOTH, at=T0)  # listed while nothing was held
    with holding(HeldSecrets([GONE])):
        output, _ = await call(db, [box(KEPT)], at=LATER)
        text = output.text() + output.model_dump_json()
    (removed,) = output.removed_containers
    assert removed.count == 1
    assert "REDACTED" in removed.names[0]
    assert GONE not in text


@pytest.mark.parametrize(
    ("before", "after"),
    [
        pytest.param(BOTH, [box(KEPT), box(GONE, "made anew")], id="recreated"),
        pytest.param(BOTH, [box(KEPT), box("renamed", GONE)], id="renamed"),
        pytest.param(
            BOTH,
            [box(KEPT), box(f"{ident(GONE)[:12]}_{GONE}", "the new one")],
            id="being-recreated-now",
        ),
        pytest.param(
            [box(KEPT), box(GONE), box(f"0123456789ab_{GONE}", "the new one")],
            [box(KEPT), box(GONE, "the new one")],
            id="was-being-recreated",
        ),
    ],
)
async def test_what_is_still_there_is_not_removed(db: Database, before: Any, after: Any) -> None:
    output = await two_looks(db, before, after)
    assert output.removed_containers == []
    assert "No removal of a container of docker host" in output.text()


async def test_renamed_and_made_anew_cannot_be_told_and_is_said(db: Database) -> None:
    output = await two_looks(db, BOTH, [box(KEPT), box("renamed", "made anew")])
    assert [r.count for r in output.removed_containers] == [1]
    assert tl.REMOVED_RENAMED in output.own_notes()


def unsaid(output: StackTimeline, words: str) -> None:
    assert output.removed_containers == []
    assert "containers removed" not in output.text()
    assert "container removed between" not in output.text()
    assert "No removal" not in output.text()
    assert f"Removed containers of docker host can't be told: {words}" in output.text()


@pytest.mark.parametrize(
    "after",
    [
        pytest.param(500, id="the-list-failed"),
        pytest.param({"message": "not a list"}, id="not-a-list"),
        pytest.param([box(KEPT), "half a row"], id="a-row-that-is-no-object"),
        pytest.param([box(KEPT), {**box("x"), "Names": []}], id="a-row-with-no-name"),
        pytest.param([box(KEPT), {**box("x"), "Id": None}], id="a-row-with-no-id"),
    ],
)
async def test_nothing_is_said_from_a_list_that_is_not_whole(db: Database, after: Any) -> None:
    await call(db, BOTH, at=T0)
    output, _ = await call(db, after, at=LATER)
    assert stored(db)[-1] is None
    unsaid(output, "one of the two looks has no whole list")


async def test_nor_where_docker_did_not_answer_its_probe(db: Database) -> None:
    output = await two_looks(db, BOTH, [box(KEPT)], version=500)
    unsaid(output, "one of the two looks has no whole list")


async def test_a_list_longer_than_a_look_keeps_is_not_kept_in_part(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(snapshots, "MAX_ROSTER", 2)
    output = await two_looks(db, BOTH, [box(KEPT), box("b"), box("c")])
    assert stored(db)[-1] is None
    unsaid(output, "one of the two looks has no whole list")


async def test_a_list_that_is_too_slow_is_left_out_and_costs_the_answer_nothing(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    await call(db, BOTH, at=T0)

    async def slow(*args: Any) -> None:
        await anyio.sleep(5)

    monkeypatch.setattr(stack_module, "PLACES_SECONDS", 0.05)
    kinds = {**KINDS, "docker": replace(KINDS["docker"], roster=slow)}
    output, _ = await call(db, [box(KEPT)], at=LATER, kinds=kinds)
    assert stored(db)[-1] is None
    unsaid(output, "one of the two looks has no whole list")


@pytest.mark.parametrize(
    "after",
    [
        pytest.param([box("other-a"), box("other-b")], id="other-names"),
        pytest.param([box(KEPT, "other host")], id="the-same-name-on-another"),
        pytest.param([], id="no-container"),
    ],
)
async def test_nothing_is_said_where_it_may_be_another_docker(db: Database, after: Any) -> None:
    output = await two_looks(db, BOTH, after)
    unsaid(output, "no container of the earlier look is there")


async def test_a_changed_address_is_not_compared(db: Database) -> None:
    output = await two_looks(db, BOTH, [box(KEPT)], url="http://192.0.2.99:2375")
    assert output.removed_containers == []
    assert "removed between" not in output.text()


async def test_a_changed_address_with_no_look_since_is_not_compared(db: Database) -> None:
    await call(db, BOTH, at=T0)
    await call(db, [box(KEPT)], at=LATER)
    output, _ = await call(db, [box(KEPT)], at=LATER + HOUR, url="http://192.0.2.99:2375")
    unsaid(output, "the address changed")


async def test_a_changed_secret_is_not_compared(db: Database) -> None:
    output = await two_looks(db, BOTH, [box(KEPT)], secret=b"another-fake-secret-0000" * 2)
    assert output.removed_containers == []
    assert "removed between" not in output.text()


async def test_one_more_list_is_asked_only_where_a_look_is_due(db: Database) -> None:
    def lists(context: FakeContext) -> int:
        return sum(r.url.path == "/containers/json" for _, r in context.read_from)

    _, first = await call(db, BOTH, at=T0)
    _, again = await call(db, BOTH, at=T0 + HOUR)
    _, health = await call(db, BOTH, at=T0 + 7 * HOUR, tool="stack_health")
    _, young = await call(db, BOTH, at=T0 + 8 * HOUR, tool="stack_health")
    assert (lists(first), lists(again), lists(health), lists(young)) == (2, 1, 1, 0)
    assert stored(db)[-1] is not None


async def test_stack_health_is_allowed_the_list(db: Database) -> None:
    spec = stack_health_tool(StackSources(tuple, KINDS, list, lambda: None))
    assert "containers" in allowed_for(spec, KINDS)["docker"]


@pytest.mark.parametrize("tool", ["stack_health", "stack_timeline"])
async def test_a_look_lists_nothing_where_the_containers_tool_is_off(
    db: Database, tool: str
) -> None:
    off = Tools(overrides={"docker_containers": ToolDefault.DISABLED})
    _, context = await call(db, BOTH, at=T0, tool=tool, tools=off)
    assert not any(r.url.path == "/containers/json" for _, r in context.read_from)
    assert stored(db) == [None]


async def test_removals_are_not_reported_where_the_containers_tool_is_off(db: Database) -> None:
    off = Tools(overrides={"docker_containers": ToolDefault.DISABLED})
    assert (await two_looks(db, BOTH, [box(KEPT)])).removed_containers
    output, _ = await call(db, [box(KEPT)], at=LATER + HOUR, tools=off)
    assert output.removed_containers == []
    assert "removed between" not in output.text()
    assert GONE not in output.text() + output.model_dump_json()


async def test_a_name_listed_between_looks_is_enough_to_name_it(db: Database) -> None:
    """A restart forgets the names; any listing of the containers holds them again."""
    await call(db, BOTH, at=T0)
    seen_names.clear()
    await call(db, BOTH, at=T0 + HOUR)  # no look is due: only the timeline's own list
    output, _ = await call(db, [box(KEPT)], at=LATER)
    (removed,) = output.removed_containers
    assert [GONE in n for n in removed.names] == [True]


async def test_with_snapshots_off_none_is_taken_and_turning_them_off_deletes_the_codes(
    db: Database,
) -> None:
    await call(db, BOTH, at=T0)
    codes = stored(db)[0]
    assert codes is not None
    output, context = await call(None, [box(KEPT)], at=LATER)
    assert sum(r.url.path == "/containers/json" for _, r in context.read_from) == 1
    assert output.removed_containers == []
    assert tl.REMOVED_UNSEEN in output.own_notes()
    db.snapshot_clear()  # what saving the setting off does
    assert stored(db) == []
    assert codes.split()[0].encode() not in kept_bytes(db)


async def test_many_removals_keep_the_answer_small(db: Database) -> None:
    many = [box(f"app{n:03d}") for n in range(400)]
    output = await two_looks(db, [box(KEPT), *many], [box(KEPT)])
    (removed,) = output.removed_containers
    assert (removed.count, len(removed.names), removed.names_not_shown) == (400, 10, 390)
    assert "and 390 more" in output.text()
    assert len(output.model_dump_json()) < 8_000


def test_the_names_held_in_memory_are_bounded(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(seen_names, "MAX_NAMES", 3)
    monkeypatch.setattr(seen_names, "MAX_INSTANCES", 2)
    seen_names.remember("a", ["1", "2", "3"])
    seen_names.remember("a", ["1", "4"])
    assert seen_names.names("a") == ("3", "1", "4")
    seen_names.remember("b", ["x"])
    seen_names.remember("c", ["y"])
    assert seen_names.names("a") == ()


async def test_a_database_of_before_gains_the_column_and_older_statements_still_run(
    db: Database,
) -> None:
    """0.6.2 names its columns: what it writes and reads works beside the new one."""
    await call(db, BOTH, at=T0)
    with sqlite3.connect(db.path) as conn:
        conn.execute(
            "INSERT INTO app_snapshot (kind, instance, taken, answered, version, warnings,"
            " errors, codes, address, space, cut) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            ("docker", "host", LATER, 1, "27.0.0", None, None, "", "a", "", 0),
        )
        conn.execute("ALTER TABLE app_snapshot DROP COLUMN containers")
    Database(db.path)  # opening adds it again
    assert stored(db) == [None, None]
