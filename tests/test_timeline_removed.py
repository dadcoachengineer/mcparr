"""stack_timeline names what two looks at a Docker say was removed (#623): a look keeps keyed
codes and nothing readable, names are held in memory only, and nothing is said of a removal
unless both lists are whole and surely of the same Docker."""

from __future__ import annotations

import hashlib
import json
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
from mcparr.cli import tool_names
from mcparr.config import Instance, ToolDefault, Tools
from mcparr.db import Database, SnapshotRow
from mcparr.health import Health
from mcparr.kinds import KINDS
from mcparr.kinds.base import Listed
from mcparr.kinds.kuma import KUMA
from mcparr.outbound.client import ServiceClient
from mcparr.runtime import Runtime, load_runtime
from mcparr.safety.redact import HeldSecrets, holding
from mcparr.service import McpService, allowed_for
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
    return hashlib.sha256(f"fixture {seed}".encode("utf-8", "surrogatepass")).hexdigest()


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
            # Written by hand, so that a lone surrogate travels as an app's JSON holds it.
            return httpx.Response(200, content=json.dumps(listed).encode())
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
    assert "its name isn't known." in output.text()
    assert tl.REMOVED_UNNAMED in output.own_notes()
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
    assert "No removal to report of a container of docker host" in output.text()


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


def running_note(output: StackTimeline) -> bool:
    return any("may be there again" in n for n in output.own_notes())


@pytest.mark.parametrize("name", [GONE, "zzqx-held-name"])
async def test_one_that_is_there_again_now_is_not_removed(db: Database, name: str) -> None:
    """The later look was taken while it was being made anew: an hour on it is listed."""
    with holding(HeldSecrets(["zzqx-held-name"])):
        await call(db, [box(KEPT), box(name)], at=T0)
        await call(db, [box(KEPT)], at=LATER, tool="stack_health")
        seen_names.clear()  # compared by code, so a restart between changes nothing
        output, _ = await call(db, [box(KEPT), box(name, "made anew")], at=LATER + HOUR)
    assert output.removed_containers == []
    assert "removed between" not in output.text()
    assert not running_note(output)


async def test_one_there_now_under_another_name_is_not_removed(db: Database) -> None:
    await call(db, BOTH, at=T0)
    await call(db, [box(KEPT)], at=LATER, tool="stack_health")
    output, _ = await call(db, [box(KEPT), box("renamed", GONE)], at=LATER + HOUR)
    assert output.removed_containers == []


async def test_only_the_ones_not_there_again_are_counted(db: Database) -> None:
    await call(db, [*BOTH, box("zzqx-other")], at=T0)
    await call(db, [box(KEPT)], at=LATER, tool="stack_health")
    output, _ = await call(db, [box(KEPT), box(GONE, "made anew")], at=LATER + HOUR)
    (removed,) = output.removed_containers
    assert removed.count == 1
    assert ["zzqx-other" in n for n in removed.names] == [True]
    assert not running_note(output)


@pytest.mark.parametrize(
    "now",
    [
        pytest.param(500, id="not-read"),
        pytest.param([box(KEPT), {**box("x"), "Id": None}], id="a-row-with-no-id"),
        pytest.param([box(KEPT), "half a row"], id="a-row-left-out"),
    ],
)
async def test_where_the_list_is_not_read_whole_it_may_be_there_again(
    db: Database, now: Any
) -> None:
    await call(db, BOTH, at=T0)
    await call(db, [box(KEPT)], at=LATER, tool="stack_health")
    output, _ = await call(db, now, at=LATER + HOUR)
    assert [r.count for r in output.removed_containers] == [1]
    assert running_note(output)
    assert "may be there again" in output.text()


async def test_a_whole_list_says_nothing_of_being_there_again(db: Database) -> None:
    assert not running_note(await two_looks(db, BOTH, [box(KEPT)]))


async def test_docker_s_containers_are_said_compared_only_where_they_are(db: Database) -> None:
    assert "which containers Docker has." in (await two_looks(db, BOTH, BOTH)).not_compared
    off = Tools(overrides={"docker_containers": ToolDefault.DISABLED})
    output, _ = await call(db, BOTH, at=LATER + HOUR, tools=off)
    assert "and which containers Docker has" not in output.text()
    assert "docker_containers is switched off" in output.not_compared


def test_with_no_docker_nothing_is_said_of_its_containers() -> None:
    kuma = [Instance(kind="kuma", name="k", url=URL)]
    off = Tools(overrides={"docker_containers": ToolDefault.DISABLED})
    assert "Docker" not in tl._not_compared((), (), kuma, off, ())


async def test_containers_are_not_said_compared_before_two_lists_were(db: Database) -> None:
    output, _ = await call(db, BOTH, at=T0)
    assert "which containers Docker has" not in output.not_compared


async def test_a_look_too_old_is_not_compared(db: Database) -> None:
    await call(db, BOTH, at=T0)
    output, _ = await call(db, [box(KEPT)], at=T0 + 20 * HOUR)
    unsaid(output, "the look before the window is more than twice the window older")


def codes(*names: str) -> tuple[str, ...]:
    with snapshots.deriving(TEST_SECRET):
        listed = [Listed(n, ident(n)) for n in names]
        return snapshots.container_codes("host", listed) or ()


def kept_row(taken: float, *names: str) -> SnapshotRow:
    return SnapshotRow(
        kind="docker",
        instance="host",
        taken=taken,
        answered=True,
        version=None,
        warnings=None,
        errors=None,
        codes=(),
        address="a",
        space=(),
        containers=codes(*names),
    )


@pytest.mark.parametrize(
    ("earlier", "latest", "why"),
    [
        pytest.param(T0, T0, "no_later_look", id="one-look-with-itself"),
        pytest.param(T0 - 20 * HOUR, LATER, "earlier_too_old", id="too-old"),
    ],
)
def test_removals_need_two_looks_that_compare(earlier: float, latest: float, why: str) -> None:
    found = snapshots.removals(
        ("docker", "host"),
        kept_row(earlier, KEPT, GONE),
        kept_row(latest, KEPT),
        since=T0 + HOUR,
        now=LATER,
    )
    assert (found.why, found.gone) == (why, ())


def test_a_container_has_another_code_on_another_docker_and_for_another_purpose() -> None:
    with snapshots.deriving(TEST_SECRET):
        here = snapshots.name_code("host", KEPT)
        assert here != snapshots.name_code("other", KEPT)
        assert here != snapshots.ident_code("host", KEPT)
        assert here != snapshots.code(KEPT)[3:]
        assert here != snapshots.code(f"name\0host\0{KEPT}")[3:]


async def test_a_name_that_only_a_look_of_stack_health_listed_is_given(db: Database) -> None:
    await call(db, BOTH, at=T0, tool="stack_health")
    output, _ = await call(db, [box(KEPT)], at=LATER)
    (removed,) = output.removed_containers
    assert [GONE in n for n in removed.names] == [True]


async def test_a_name_with_a_lone_surrogate_does_not_take_the_answer_down(db: Database) -> None:
    bad = "zzqx-\ud800-name"
    output = await two_looks(db, [box(KEPT), box(bad)], [box(KEPT)])
    assert [r.count for r in output.removed_containers] == [1]
    output.text().encode("utf-8")
    output.model_dump_json().encode("utf-8")
    again, _ = await call(db, [box(KEPT), box(bad)], at=LATER + HOUR)
    assert again.removed_containers == []


def test_names_are_dropped_for_an_instance_that_is_no_longer_kept() -> None:
    seen_names.remember("a", ["1"])
    seen_names.remember("b", ["2"])
    seen_names.keep(["b"])
    seen_names.remember("a", ["3"])
    assert (seen_names.names("a"), seen_names.names("b")) == ((), ("2",))


async def test_counts_of_one_are_said_in_the_singular(db: Database) -> None:
    await call(db, [box(KEPT), box(GONE), box("zzqx-two")], at=T0)
    seen_names.clear()
    seen_names.remember("host", ["zzqx-two"])
    output, _ = await call(db, [box(KEPT)], at=LATER)
    assert "and 1 whose name isn't known" in output.text()
    assert tl.REMOVED_UNNAMED in output.own_notes()


async def test_nothing_new_is_not_said_beside_a_removal(db: Database) -> None:
    quiet = await two_looks(db, BOTH, BOTH)
    assert "Nothing new in what was read" in quiet.text()
    output, _ = await call(db, [box(KEPT)], at=LATER + 7 * HOUR)
    assert output.removed_containers
    assert "Nothing new in what was read" not in output.text()


def test_the_service_drops_names_when_snapshots_or_the_docker_go(tmp_path: Path) -> None:
    def configured(server: str, instances: str) -> Runtime:
        (tmp_path / "config.yaml").write_text(f"server: {server}\ninstances: {instances}\n")
        return load_runtime(
            tmp_path,
            kinds={k: v.schema for k, v in KINDS.items()},
            tools=tool_names(KINDS),
            env={},
            create_credentials=True,
        )

    def started(server: str, instances: str) -> McpService:
        return McpService(
            runtime=configured(server, instances),
            kinds=KINDS,
            db=Database(tmp_path / "mcparr.db"),
            health=Health(),
        )

    docker = f"[{{kind: docker, name: host, url: '{URL}'}}]"
    switched_off = f"[{{kind: docker, name: host, url: '{URL}', enabled: false}}]"
    started("{keep_snapshots: false}", docker)  # said from the start, before any reload
    seen_names.remember("host", [GONE])
    assert seen_names.names("host") == ()
    service = started("{}", docker)
    for server, instances, held in [
        ("{}", docker, True),
        ("{keep_snapshots: false}", docker, False),
        ("{}", "[]", False),
        ("{}", switched_off, False),
    ]:
        service.use(configured("{}", docker))
        seen_names.remember("host", [GONE])
        service.use(configured(server, instances))
        assert seen_names.names("host") == ((GONE,) if held else ()), (server, instances)
        seen_names.remember("host", [GONE])  # a listing that ends after the change
        assert bool(seen_names.names("host")) == held


async def test_an_earlier_list_that_was_empty_is_compared(db: Database) -> None:
    output = await two_looks(db, [], BOTH)
    assert output.removed_containers == []
    assert "No removal to report of a container of docker host" in output.text()


async def test_a_list_not_read_says_nothing_of_being_there_again_where_nothing_is_gone(
    db: Database,
) -> None:
    await call(db, BOTH, at=T0)
    await call(db, BOTH, at=LATER, tool="stack_health")
    output, _ = await call(db, 500, at=LATER + HOUR)
    assert output.removed_containers == []
    assert not running_note(output)


async def test_one_there_again_is_not_said_to_have_been_in_both_looks(db: Database) -> None:
    await call(db, BOTH, at=T0)
    await call(db, [box(KEPT)], at=LATER, tool="stack_health")
    output, _ = await call(db, [box(KEPT), box(GONE, "made anew")], at=LATER + HOUR)
    assert "No removal to report of a container of docker host" in output.text()
    assert "No removal of" not in output.text()
