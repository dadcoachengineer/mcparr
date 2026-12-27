"""The looks ``stack_timeline`` takes itself, and the free space a look keeps (#537): a first call
ever, a second a day later, one app down, one app slow, the off switch, and the figures."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from kind_harness import TEST_SECRET, FakeContext
from test_snapshots import (
    ADDRESS,
    HOUR,
    SINCE,
    T0,
    count,
    health,
    row,
    said,
    seeded,
    stored,
    wired,
)
from test_stack_health_warnings import check, sonarr
from test_stack_timeline import NOW, paged

from mcparr import download_code, person_code, snapshots
from mcparr.config import Instance, Tools
from mcparr.db import BUSY_TIMEOUT_MS, Database
from mcparr.kinds import KINDS
from mcparr.kinds.kuma import KUMA
from mcparr.kinds.radarr import RADARR
from mcparr.kinds.sonarr import SONARR
from mcparr.snapshots import Snapshots
from mcparr.tools import stack as stack_module
from mcparr.tools import timeline as tl
from mcparr.tools.stack import StackSources
from mcparr.tools.timeline import StackTimeline, stack_timeline_tool

pytestmark = pytest.mark.anyio


@pytest.fixture
def db(tmp_path: Path) -> Database:
    return Database(tmp_path / "mcparr.db")


GB = 1_000_000_000
TB = 1000 * GB
TV_PATH = "/data/media/tv-private-shelf"
FILM_PATH = "/data/media/film-private-shelf"
EARLY = SINCE - 600


def tv_world(
    *,
    version: str = "4.0.9",
    free: int | None = 3 * TB + 400 * GB,
    path: str = TV_PATH,
    status: int = 200,
    health_rows: list[dict[str, str]] | None = None,
) -> dict[str, Any]:
    """What a Sonarr answers: its history (empty), its probe, its warnings and its root folder."""

    def status_answer(request: httpx.Request) -> httpx.Response:
        if status != 200:
            return httpx.Response(status)
        return httpx.Response(200, json={"version": version, "appName": "Sonarr"})

    folders = [] if free is None else [{"path": path, "freeSpace": free, "accessible": True}]
    return {
        "/api/v3/history": paged([]),
        "/api/v3/system/status": status_answer,
        "/api/v3/health": health_rows if health_rows is not None else [],
        "/api/v3/rootfolder": folders,
    }


def instances(*names: str) -> list[Instance]:
    return [
        Instance(kind="sonarr", name=n, url=f"http://192.0.2.{20 + i}:8989")
        for i, n in enumerate(names)
    ]


async def look_around(
    db: Database | None,
    listed: list[Instance],
    world: dict[str, Any],
    *,
    now: float = T0,
    arguments: dict[str, Any] | None = None,
    tools: Tools | None = None,
) -> tuple[StackTimeline, FakeContext]:
    store = Snapshots(db, clock=lambda: now) if db is not None else None
    spec = stack_timeline_tool(
        StackSources(
            lambda: listed, KINDS, list, tools=lambda: tools or Tools(), snapshots=lambda: store
        ),
        clock=lambda: NOW,
    )
    radarrs = {i.name for i in listed if i.kind == "radarr"}
    others = {n: (RADARR if n in radarrs else SONARR, a) for n, a in world.items()}
    context = FakeContext(KUMA, spec, {}, instances=(), others=others)
    model = spec.input_model.model_validate({"since": "1d", **(arguments or {})})
    with download_code.deriving(TEST_SECRET), person_code.deriving(TEST_SECRET), wired():
        output = await spec.run(context, model)
    assert isinstance(output, StackTimeline)
    assert output.text()
    return output, context


def asked(context: FakeContext, path: str) -> list[str]:
    return [name for name, request in context.read_from if request.url.path == path]


def place(path: str, free: int) -> str:
    with wired():
        return f"{snapshots.code(path)}:{free}"


def with_space(name: str, at: float, path: str, free: int, **fields: Any) -> Any:
    return row(name, at=at, address=address_of(name), space=(place(path, free),), **fields)


def address_of(name: str) -> str:
    with wired():
        return snapshots.code(f"http://192.0.2.{20 + ('tv', 'tv4k').index(name)}:8989")


# --- stack_health: the free space of a look -------------------------------------------------------


def arr(folders: Any, **extra: Any) -> Callable[[httpx.Request], httpx.Response]:
    base = sonarr([])

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/rootfolder"):
            if isinstance(folders, int):
                return httpx.Response(folders)
            return httpx.Response(200, json=folders)
        response: httpx.Response = base(request)
        return response

    return answer


async def test_a_look_keeps_a_keyed_code_of_each_root_folder_and_its_free_bytes(
    db: Database, tmp_path: Path
) -> None:
    folders = [
        {"path": TV_PATH, "freeSpace": 3 * TB, "accessible": True},
        {"path": "/data/gone", "freeSpace": 5 * TB, "accessible": False},
        {"path": "/data/nofree", "accessible": True},
    ]
    await health(db, now=T0, answer=arr(folders))
    found = db.snapshot_looks({("sonarr", "tv")}, T0)[("sonarr", "tv")][0]
    assert found is not None
    assert found.space == (place(TV_PATH, 3 * TB),)
    seen = b"".join(p.read_bytes() for p in tmp_path.iterdir() if p.name.startswith("mcparr.db"))
    assert TV_PATH.encode() not in seen
    assert b"tv-private-shelf" not in seen
    assert b"/data/gone" not in seen
    assert str(3 * TB).encode() in seen  # the free bytes are kept, a number and no path


async def test_the_places_are_read_once_in_six_hours_and_a_day_later_again(db: Database) -> None:
    _, first = await health(db, now=T0, answer=arr([{"path": TV_PATH, "freeSpace": 4 * TB}]))
    _, again = await health(db, now=T0 + 2 * HOUR, answer=arr([{"path": TV_PATH, "freeSpace": 1}]))
    _, day = await health(db, now=T0 + 24 * HOUR, answer=arr([{"path": TV_PATH, "freeSpace": 3}]))
    assert first.paths.count("/api/v3/rootfolder") == 1
    assert again.paths.count("/api/v3/rootfolder") == 0
    assert day.paths.count("/api/v3/rootfolder") == 1
    rows = [r for r in (db.snapshot_looks({("sonarr", "tv")}, T0 + 25 * HOUR)[("sonarr", "tv")])]
    assert rows[0] is not None
    assert rows[0].space == (place(TV_PATH, 3),)


async def test_a_kind_with_no_places_is_asked_for_none(db: Database) -> None:
    from test_stack_health_warnings import Context

    from mcparr.config import EnvReference
    from mcparr.tools.stack import stack_health_tool

    def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/system/status"):
            return httpx.Response(200, json={"version": "2.0.1", "appName": "Prowlarr"})
        return httpx.Response(200, json=[])

    context = Context({"idx": KINDS["prowlarr"]}, {"idx": answer})
    listed = [
        Instance(
            kind="prowlarr", name="idx", url=ADDRESS, credential={"api_key": EnvReference(env="K")}
        )
    ]
    store = Snapshots(db, clock=lambda: T0)
    spec = stack_health_tool(
        StackSources(lambda: listed, KINDS, lambda: [], lambda: None, snapshots=lambda: store)
    )
    with wired():
        await spec.run(context, spec.input_model())
    assert not any("rootfolder" in p for p in context.paths)
    assert stored(db, "prowlarr", "idx") == [T0]


async def test_places_that_cannot_be_read_leave_the_look_and_the_answer_as_they_were(
    db: Database,
) -> None:
    for broken in (500, "not a list"):
        good, _ = await health(db, now=T0 + 100 * HOUR, keep=False, answer=arr([]))
        got, _ = await health(db, now=T0 + (broken == 500) * 0 + 200 * HOUR, answer=arr(broken))
        assert got.text() == good.text()
    found = db.snapshot_looks({("sonarr", "tv")}, T0 + 300 * HOUR)[("sonarr", "tv")][1]
    assert found is not None
    assert found.answered is True
    assert found.space == ()


async def test_slow_places_cost_the_answer_nothing(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(stack_module, "PLACES_SECONDS", 0.05)
    base = sonarr([])

    def slow(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/rootfolder"):
            raise httpx.ReadTimeout("slow", request=request)
        response: httpx.Response = base(request)
        return response

    started = time.monotonic()
    answer, _ = await health(db, now=T0, answer=slow)
    assert time.monotonic() - started < 2
    assert answer.instances[0].state == "ok"
    assert stored(db) == [T0]


# --- stack_timeline takes a look itself -----------------------------------------------------------


async def test_a_first_call_ever_takes_a_look_of_each_app_and_says_how_many(db: Database) -> None:
    listed = instances("tv", "tv4k")
    output, context = await look_around(
        db, listed, {"tv": tv_world(), "tv4k": tv_world(version="4.0.1")}
    )
    assert output.looks.taken == 2
    assert output.looks.not_taken == []
    assert stored(db) == [T0]
    assert stored(db, "sonarr", "tv4k") == [T0]
    assert asked(context, "/api/v3/system/status") == ["tv", "tv4k"]
    assert asked(context, "/api/v3/health") == ["tv", "tv4k"]
    assert asked(context, "/api/v3/rootfolder") == ["tv", "tv4k"]
    text = said(output)
    assert output.looks.first_looks == 2
    assert "First look at 2 apps: nothing is compared for them yet" in text
    assert "from the next look on" in text
    assert "Took 2 looks" not in text
    # a first look is nothing to compare with: no app is called unchanged
    assert output.looks.compared == 0
    assert "no version, warning or answering differs" not in text
    assert "no look at or before the start of the window" in text


async def test_a_second_call_within_six_hours_asks_the_apps_for_nothing_more(
    db: Database,
) -> None:
    listed = instances("tv")
    await look_around(db, listed, {"tv": tv_world()})
    output, context = await look_around(db, listed, {"tv": tv_world()}, now=T0 + 3 * HOUR)
    assert output.looks.taken == 0
    assert asked(context, "/api/v3/system/status") == []
    assert asked(context, "/api/v3/rootfolder") == []
    assert asked(context, "/api/v3/history") == ["tv"]  # the call's own reads go on
    assert "Took" not in said(output)
    assert stored(db) == [T0]


async def test_a_second_call_a_day_later_compares_with_what_was_just_read(db: Database) -> None:
    listed = instances("tv")
    # the look of yesterday, from stack_health, at 08:00 the day before
    seeded(db, with_space("tv", T0 - 25 * HOUR, TV_PATH, 5 * TB, version="4.0.8"))
    output, _ = await look_around(
        db, listed, {"tv": tv_world(version="4.0.9", free=3 * TB + 400 * GB)}
    )
    assert output.looks.taken == 1
    [change] = output.app_changes
    assert (change.what, change.before, change.after) == ("version_changed", "4.0.8", "4.0.9")
    assert change.later == "2026-12-25T08:00:00Z"  # now is now
    [drop] = output.space_drops
    assert drop.apps == ["sonarr tv"]
    assert (drop.before_bytes, drop.after_bytes) == (5 * TB, 3 * TB + 400 * GB)
    assert drop.down_bytes == 1600 * GB
    assert drop.see == "sonarr_storage"
    text = said(output)
    assert "free space down by 1.6 TB (to 3.4 TB): sonarr tv" in text
    assert "sonarr_storage shows where" in text
    assert TV_PATH not in text + str(output.model_dump())


async def test_one_app_down_is_a_look_of_an_app_that_did_not_answer(db: Database) -> None:
    listed = instances("tv", "tv4k")
    seeded(
        db,
        with_space("tv", T0 - 25 * HOUR, TV_PATH, 5 * TB, version="4.0.8"),
        with_space("tv4k", T0 - 25 * HOUR, FILM_PATH, 5 * TB, version="4.0.8"),
    )
    output, _ = await look_around(
        db,
        listed,
        {
            "tv": tv_world(status=503),
            "tv4k": tv_world(version="4.0.8", free=5 * TB, path=FILM_PATH),
        },
    )
    assert output.looks.taken == 2
    assert [(c.instance, c.what) for c in output.app_changes] == [("tv", "stopped_answering")]
    assert output.space_drops == []
    assert "stopped answering" in said(output)
    # the app that is down is not said to have kept its space: only tv4k's was compared
    assert output.looks.space_compared == 1


async def test_one_app_that_hangs_costs_one_call_and_is_asked_again_after_an_hour(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    # The app that answers is held to the limit too, so it leaves it time on a slow machine.
    monkeypatch.setattr(tl, "LOOK_SECONDS", 2.0)
    real = stack_module._probe
    hanging = {"on": True}
    probed: list[str] = []

    async def probe(context: Any, instance: Instance, kind: Any) -> Any:
        probed.append(instance.name)
        if instance.name == "tv4k" and hanging["on"]:
            await anyio.sleep(30)
        return await real(context, instance, kind)

    monkeypatch.setattr(stack_module, "_probe", probe)
    listed = instances("tv", "tv4k")
    seeded(
        db,
        with_space("tv", T0 - 25 * HOUR, TV_PATH, 5 * TB, version="4.0.8"),
        with_space("tv4k", T0 - 25 * HOUR, FILM_PATH, 5 * TB, version="4.0.8"),
    )
    world = {"tv": tv_world(), "tv4k": tv_world(version="4.0.8", path=FILM_PATH, free=5 * TB)}
    # The first call: tv gives its look, tv4k is cut at the limit and noted as not given.
    started = time.monotonic()
    output, _ = await look_around(db, listed, world)
    assert time.monotonic() - started < 4
    assert output.looks.taken == 1
    assert output.looks.not_taken == ["tv4k"]
    assert [c.what for c in output.app_changes] == ["version_changed"]  # not "stopped answering"
    assert "Did not answer within 2 s" in said(output)
    assert "not a change of the app" in said(output)
    assert len(stored(db, "sonarr", "tv4k")) == 2  # the old look and the mark
    # The second call, a minute later: tv4k is not asked at all, so it costs nothing.
    probed.clear()
    started = time.monotonic()
    output, _ = await look_around(db, listed, world, now=T0 + 60)
    assert time.monotonic() - started < 2  # the limit: it was not waited for
    assert "tv4k" not in probed
    assert output.looks.not_taken == []
    assert not [c for c in output.app_changes if c.instance == "tv4k"]
    # An hour on it is asked again; this time it answers, and its look replaces the mark.
    hanging["on"] = False
    output, _ = await look_around(db, listed, world, now=T0 + HOUR + 61)
    assert "tv4k" in probed
    assert output.looks.not_taken == []
    assert len(stored(db, "sonarr", "tv4k")) == 2  # the old look and the new look; no mark left


async def test_a_look_dated_after_now_is_due_and_goes(db: Database) -> None:
    ahead = T0 + 10 * 24 * HOUR  # a clock that was wrong
    db.snapshot_take([row("tv", at=ahead)], now=ahead)
    store = Snapshots(db, clock=lambda: T0)
    assert await store.due([("sonarr", "tv")]) == {("sonarr", "tv")}
    assert db.snapshot_take([row("tv", at=T0)], now=T0) == 1
    assert stored(db) == [T0]


async def test_the_nothing_differs_note_counts_what_was_read_at_both_looks(db: Database) -> None:
    listed = instances("tv", "tv4k")
    seeded(
        db,
        row("tv", at=T0 - 25 * HOUR, version=None, warnings=None, address=address_of("tv")),
        row(
            "tv4k",
            at=T0 - 25 * HOUR,
            answered=False,
            version=None,
            warnings=None,
            address=address_of("tv4k"),
        ),
        row("tv", at=T0 - 7 * HOUR, version=None, warnings=None, address=address_of("tv")),
        row(
            "tv4k",
            at=T0 - 7 * HOUR,
            answered=False,
            version=None,
            warnings=None,
            address=address_of("tv4k"),
        ),
    )
    output, _ = await look_around(
        db, listed, {"tv": tv_world(), "tv4k": tv_world()}, now=T0 - 2 * HOUR
    )
    looks = output.looks
    assert (looks.versions_compared, looks.warnings_compared) == (0, 0)
    assert looks.down_at_both == ["sonarr tv4k"]
    text = said(output)
    assert "no version differs" not in text
    assert "no warning differs" not in text
    assert "Did not answer at either look" in text
    assert "sonarr tv4k" in text


def test_a_call_gives_the_database_one_second_as_shipped(shipped_looks_seconds: float) -> None:
    assert shipped_looks_seconds == 1.0
    # What the other tests run with, and below the wait for a lock, so that a lock still shows.
    assert shipped_looks_seconds < snapshots.DB_SECONDS < BUSY_TIMEOUT_MS / 1000


async def test_a_locked_database_costs_the_answer_one_second_at_most(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sqlite3

    monkeypatch.setattr(snapshots, "DB_SECONDS", 0.3)
    db = Database(tmp_path / "mcparr.db")
    holder = sqlite3.connect(db.path, isolation_level=None)
    holder.execute("BEGIN EXCLUSIVE")
    try:
        started = time.monotonic()
        output, _ = await look_around(db, instances("tv"), {"tv": tv_world()})
        took = time.monotonic() - started
    finally:
        holder.execute("ROLLBACK")
        holder.close()
    assert took < 2.0
    assert output.looks.taken == 0


async def test_nothing_is_written_when_nothing_is_due(db: Database, monkeypatch: Any) -> None:
    seeded(db, with_space("tv", T0 - HOUR, TV_PATH, 5 * TB))
    writes: list[int] = []
    real = db.snapshot_take

    def counted(*args: Any, **kwargs: Any) -> int:
        writes.append(1)
        return real(*args, **kwargs)

    monkeypatch.setattr(db, "snapshot_take", counted)
    await look_around(db, instances("tv"), {"tv": tv_world()})
    assert writes == []
    await health(db, now=T0)
    assert writes == []


async def test_with_the_setting_off_the_apps_are_asked_for_nothing_at_all(db: Database) -> None:
    listed = instances("tv")
    output, context = await look_around(None, listed, {"tv": tv_world()})
    assert output.looks.state == "off"
    assert output.looks.taken == 0
    for path in ("/api/v3/system/status", "/api/v3/health", "/api/v3/rootfolder"):
        assert asked(context, path) == []
    assert stored(db) == []
    assert "Took" not in said(output)


async def test_a_database_that_cannot_be_read_asks_the_apps_for_nothing(db: Database) -> None:
    from test_snapshots import Unreadable

    store: Any = Unreadable()
    spec = stack_timeline_tool(
        StackSources(lambda: instances("tv"), KINDS, list, snapshots=lambda: store),
        clock=lambda: NOW,
    )
    context = FakeContext(KUMA, spec, {}, instances=(), others={"tv": (SONARR, tv_world())})
    with download_code.deriving(TEST_SECRET), person_code.deriving(TEST_SECRET), wired():
        output = await spec.run(context, spec.input_model.model_validate({"since": "1d"}))
    assert isinstance(output, StackTimeline)
    assert asked(context, "/api/v3/system/status") == []
    assert output.looks.state == "unavailable"


async def test_a_look_it_takes_is_the_same_as_the_one_stack_health_takes(db: Database) -> None:
    listed = instances("tv")
    await look_around(db, listed, {"tv": tv_world(health_rows=[check("warning", "Down")])})
    mine = db.snapshot_looks({("sonarr", "tv")}, T0)[("sonarr", "tv")][0]
    assert mine is not None
    assert (mine.answered, mine.version, mine.warnings, mine.errors) == (True, "4.0.9", 1, 0)
    assert len(mine.codes) == 1
    assert mine.space == (place(TV_PATH, 3 * TB + 400 * GB),)


async def test_a_look_taken_by_the_timeline_keeps_no_path_title_or_message(
    db: Database, tmp_path: Path
) -> None:
    rows = [
        {"source": "S", "type": "warning", "message": "Indexer Rutabaga4242 down at /data/media/x"}
    ]
    await look_around(db, instances("tv"), {"tv": tv_world(health_rows=rows)})
    seen = b"".join(p.read_bytes() for p in tmp_path.iterdir() if p.name.startswith("mcparr.db"))
    for value in (b"Rutabaga4242", TV_PATH.encode(), b"/data/media"):
        assert value not in seen


# --- the figures ----------------------------------------------------------------------------------


async def drop(db: Database, before: int, after: int) -> StackTimeline:
    seeded(db, with_space("tv", T0 - 25 * HOUR, TV_PATH, before))
    output, _ = await look_around(db, instances("tv"), {"tv": tv_world(free=after)})
    return output


async def test_a_fall_of_50_gb_and_a_tenth_is_a_line(db: Database) -> None:
    output = await drop(db, 400 * GB, 350 * GB)  # 50 GB, 12.5%
    assert [d.down_bytes for d in output.space_drops] == [50 * GB]


async def test_a_fall_under_50_gb_is_none_even_where_it_is_most_of_the_room(db: Database) -> None:
    output = await drop(db, 60 * GB, 20 * GB)  # 40 GB, two thirds
    assert output.space_drops == []
    assert output.looks.space_compared == 1
    assert "Free space compared for 1 app: none fell by 50 GB and a tenth." in said(output)


async def test_a_fall_under_a_tenth_is_none_even_where_it_is_over_50_gb(db: Database) -> None:
    output = await drop(db, 10 * TB, 9500 * GB)  # 500 GB, 5%
    assert output.space_drops == []


async def test_free_space_that_rose_is_no_line(db: Database) -> None:
    assert (await drop(db, 1 * TB, 4 * TB)).space_drops == []


async def test_two_apps_on_one_disk_are_one_line_naming_both(db: Database) -> None:
    listed = instances("tv", "tv4k")
    seeded(
        db,
        with_space("tv", T0 - 25 * HOUR, TV_PATH, 5 * TB),
        with_space("tv4k", T0 - 25 * HOUR, FILM_PATH, 5 * TB - 1 * GB),
    )
    output, _ = await look_around(
        db,
        listed,
        {
            "tv": tv_world(free=3 * TB, path=TV_PATH),
            "tv4k": tv_world(free=3 * TB - 2 * GB, path=FILM_PATH),
        },
    )
    [line] = output.space_drops
    assert line.apps == ["sonarr tv", "sonarr tv4k"]
    assert said(output).count("free space down by") == 1


async def test_two_apps_on_two_disks_are_two_lines(db: Database) -> None:
    listed = instances("tv", "tv4k")
    seeded(
        db,
        with_space("tv", T0 - 25 * HOUR, TV_PATH, 5 * TB),
        with_space("tv4k", T0 - 25 * HOUR, FILM_PATH, 9 * TB),
    )
    output, _ = await look_around(
        db,
        listed,
        {
            "tv": tv_world(free=3 * TB, path=TV_PATH),
            "tv4k": tv_world(free=7 * TB, path=FILM_PATH),
        },
    )
    assert len(output.space_drops) == 2


async def test_a_place_that_is_new_or_gone_is_not_compared(db: Database) -> None:
    seeded(db, with_space("tv", T0 - 25 * HOUR, "/data/old-folder", 5 * TB))
    output, _ = await look_around(db, instances("tv"), {"tv": tv_world(free=1 * TB)})
    assert output.space_drops == []
    assert output.looks.space_compared == 0


async def test_the_threshold_is_in_the_field_description() -> None:
    description = StackTimeline.model_fields["space_drops"].description or ""
    assert "50 GB" in description
    assert "a tenth" in description


async def test_the_text_and_the_notes_carry_the_same_sentences(db: Database) -> None:
    output = await drop(db, 5 * TB, 3 * TB)
    for note in output.own_notes():
        assert note in output.text()
    assert count(db) >= 1


# --- the switch, for good (#537) -------------------------------------------------------------


async def test_a_look_taken_by_a_call_under_way_when_the_looks_are_deleted_is_not_kept(
    db: Database,
) -> None:
    store = Snapshots(db, clock=lambda: T0)
    assert await store.due([("sonarr", "tv")]) == {("sonarr", "tv")}  # the call has begun
    db.snapshot_clear()  # the switch goes off while it runs
    look = snapshots.Look("sonarr", "tv", ADDRESS, True, "4.0.9", 0, 0, (), ())
    with snapshots.deriving(TEST_SECRET):
        assert await store.take([look], now=T0) == 0
    assert count(db) == 0
    # A call that begins after the deletion (the switch back on) keeps its looks.
    fresh = Snapshots(db, clock=lambda: T0)
    await fresh.due([("sonarr", "tv")])
    with snapshots.deriving(TEST_SECRET):
        assert await fresh.take([look], now=T0) == 1


def test_a_clear_by_the_prune_stops_a_store_taken_before_it_too(db: Database) -> None:
    epoch = db.snapshot_epoch()
    db.snapshot_keep(set(), now=T0, enabled=False)
    assert db.snapshot_take([row(at=T0)], now=T0, epoch=epoch) == 1  # nothing was there: no bump
    db.snapshot_keep(set(), now=T0, enabled=False)
    assert db.snapshot_take([row("film", at=T0 + 7 * HOUR)], now=T0 + 7 * HOUR, epoch=epoch) == 0


def test_the_codes_are_not_left_in_the_bytes_of_the_database_or_its_log(tmp_path: Path) -> None:
    db = Database(tmp_path / "mcparr.db")
    marker = "sc-zzmarkerqqqqzzmarker"
    db.snapshot_take([row(at=T0, codes=(marker,), space=(f"{marker}:123",))], now=T0)

    def everything() -> bytes:
        return b"".join(p.read_bytes() for p in tmp_path.glob("mcparr.db*") if p.is_file())

    assert marker.encode() in everything()
    db.snapshot_clear()
    assert marker.encode() not in everything()
    wal = tmp_path / "mcparr.db-wal"
    assert not wal.exists() or wal.stat().st_size == 0


def test_the_prune_with_the_setting_off_leaves_no_codes_either(tmp_path: Path) -> None:
    db = Database(tmp_path / "mcparr.db")
    marker = "sc-yymarkerqqqqyymarker"
    db.snapshot_take([row(at=T0, codes=(marker,))], now=T0)
    db.snapshot_keep(set(), now=T0, enabled=False)
    data = b"".join(p.read_bytes() for p in tmp_path.glob("mcparr.db*") if p.is_file())
    assert marker.encode() not in data


def test_a_refused_truncation_does_not_fail_the_clear(db: Database, monkeypatch: Any) -> None:
    import sqlite3

    real = sqlite3.connect

    class Refusing:
        def __init__(self, conn: sqlite3.Connection) -> None:
            self.conn = conn

        def execute(self, sql: str, *rest: Any) -> Any:
            if "wal_checkpoint" in sql:
                raise sqlite3.OperationalError("database is locked")
            return self.conn.execute(sql, *rest)

        def close(self) -> None:
            self.conn.close()

    db.snapshot_take([row(at=T0)], now=T0)
    monkeypatch.setattr(
        "mcparr.db.sqlite3.connect",
        lambda *a, **k: Refusing(real(*a, **k)),
    )
    db.snapshot_clear()
    monkeypatch.undo()
    assert count(db) == 0


async def test_two_apps_whose_figures_agree_are_said_to_be_probably_one_disk(db: Database) -> None:
    listed = instances("tv", "tv4k")
    seeded(
        db,
        with_space("tv", T0 - 25 * HOUR, TV_PATH, 5 * TB),
        with_space("tv4k", T0 - 25 * HOUR, FILM_PATH, 5 * TB),
    )
    output, _ = await look_around(
        db,
        listed,
        {
            "tv": tv_world(free=3 * TB + 400 * GB),
            "tv4k": tv_world(path=FILM_PATH, free=3 * TB + 400 * GB),
        },
    )
    assert [len(d.apps) for d in output.space_drops] == [2]
    assert "probably one disk, sonarr tv, sonarr tv4k" in said(output)


async def test_a_cut_of_the_falls_in_free_space_says_how_many_more(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    from mcparr.snapshots import SpaceChange

    many = [SpaceChange((("sonarr", f"a{n}"),), 10 * TB, 5 * TB, T0 - 86400, T0) for n in range(25)]
    real = snapshots.compare

    def compare(*args: Any, **kwargs: Any) -> Any:
        found = real(*args, **kwargs)
        found.space[:] = many
        return found

    monkeypatch.setattr(snapshots, "compare", compare)
    seeded(db, with_space("tv", T0 - 25 * HOUR, TV_PATH, 5 * TB))
    output, _ = await look_around(db, instances("tv"), {"tv": tv_world()}, now=T0 - 2 * HOUR)
    assert len(output.space_drops) == tl.MAX_CHANGES
    assert output.space_drops_not_shown == 5
    assert "5 more falls in free space not shown" in said(output)


async def test_a_look_inside_the_window_is_a_look_so_the_next_one_is_not_the_first(
    db: Database,
) -> None:
    seeded(db, with_space("tv", T0 - 7 * HOUR, TV_PATH, 5 * TB))
    output, _ = await look_around(db, instances("tv"), {"tv": tv_world()})
    assert output.looks.taken == 1
    assert output.looks.first_looks == 0
    assert "First look" not in said(output)
    assert "Took 1 look" in said(output)
