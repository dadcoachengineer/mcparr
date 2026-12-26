"""stack_timeline says how much space was free at each app's latest look, from what that look
kept: with its time, no request of its own, and nothing for an app with no figure (#627)."""

from __future__ import annotations

from dataclasses import replace
from typing import Any

import anyio
import httpx
import pytest
from test_snapshots import HOUR, T0, row, seeded, wired
from test_snapshots_looks import (
    FILM_PATH,
    GB,
    TB,
    TV_PATH,
    address_of,
    asked,
    db,
    instances,
    look_around,
    place,
    tv_world,
    with_space,
)

from mcparr import snapshots
from mcparr.config import Instance, ToolDefault, Tools
from mcparr.db import Database, DatabaseError
from mcparr.service import _answer_size
from mcparr.tools import timeline as tl
from mcparr.tools.fit import MAX_RESULT_BYTES

__all__ = ["db"]

pytestmark = pytest.mark.anyio

WHEN = "2025-12-15"
BOTH = {"tv": tv_world(), "tv4k": tv_world()}
HEAD = "Free space at the latest look:"


def lines(text: str) -> list[str]:
    """The lines of the free space, in the text before the structured part."""
    every = text.split("\n")
    if HEAD not in every:
        return []
    found = []
    for line in every[every.index(HEAD) + 1 :]:
        if not line.startswith("  "):
            break
        found.append(line.strip())
    return found


def all_read(output: Any) -> None:
    """Where something is not shown, it is not because the app could not be read."""
    assert [name for name, s in output.sources.items() if s.state == "not_read"] == []


async def test_the_figure_of_the_latest_look_is_said_with_its_time_and_no_request_is_made(
    db: Database,
) -> None:
    seeded(db, with_space("tv", T0 - HOUR, TV_PATH, 3 * TB))
    output, context = await look_around(db, instances("tv"), {"tv": tv_world(free=1)})
    (disk,) = output.free_space
    assert (disk.apps, disk.free_bytes) == (["sonarr tv"], 3 * TB)
    assert disk.at.endswith("Z")
    (line,) = lines(output.text())
    assert line.startswith("3.0 TB free at ")
    assert f"{disk.at[:10]} {disk.at[11:16]}Z" in line
    assert "now" not in line
    assert asked(context, "/api/v3/rootfolder") == []


async def test_a_due_look_adds_no_request_to_the_one_it_makes(db: Database) -> None:
    output, context = await look_around(db, instances("tv"), {"tv": tv_world(free=2 * TB)})
    assert [d.free_bytes for d in output.free_space] == [2 * TB]
    assert asked(context, "/api/v3/rootfolder") == ["tv"]


async def test_apps_whose_figures_agree_are_one_line_and_other_disks_their_own(
    db: Database,
) -> None:
    seeded(
        db,
        with_space("tv", T0 - HOUR, TV_PATH, 4 * TB),
        with_space("tv4k", T0 - 2 * HOUR, FILM_PATH, 4 * TB + 10 * GB),
    )
    listed = instances("tv", "tv4k")
    output, _ = await look_around(db, listed, BOTH)
    (disk,) = output.free_space
    assert disk.apps == ["sonarr tv", "sonarr tv4k"]
    assert disk.free_bytes == 4 * TB  # the newest look's figure, with its time
    assert lines(output.text()) == [
        f"4.0 TB free at {disk.at[:10]} {disk.at[11:16]}Z: probably one disk, sonarr tv, "
        "sonarr tv4k (sonarr_storage shows the current figure)"
    ]
    assert TV_PATH not in output.model_dump_json() + output.text()

    other = Database(db.path.with_name("other.db"))
    seeded(other, with_space("tv", T0 - HOUR, TV_PATH, 4 * TB))
    seeded(other, with_space("tv4k", T0 - HOUR, FILM_PATH, TB))
    output, _ = await look_around(other, listed, BOTH)
    assert [(d.free_bytes, d.apps) for d in output.free_space] == [
        (TB, ["sonarr tv4k"]),
        (4 * TB, ["sonarr tv"]),
    ]
    assert len(lines(output.text())) == 2


async def test_an_app_whose_storage_tool_is_off_shows_no_figure(db: Database) -> None:
    seeded(db, with_space("tv", T0 - HOUR, TV_PATH, 3 * TB))
    off = Tools(overrides={"sonarr_storage": ToolDefault.DISABLED})
    output, _ = await look_around(db, instances("tv"), {"tv": tv_world()}, tools=off)
    all_read(output)
    assert output.free_space == []
    assert lines(output.text()) == []
    assert "3.0 TB" not in output.text()
    assert str(3 * TB) not in output.model_dump_json()


async def test_a_shared_disk_names_only_the_apps_whose_tool_is_on(db: Database) -> None:
    film = "http://192.0.2.30:7878"
    with wired():
        address = snapshots.code(film)
    space = (place(FILM_PATH, 4 * TB + GB),)
    seeded(
        db,
        row("film", kind="radarr", at=T0 - HOUR, address=address, space=space),
        with_space("tv", T0 - 2 * HOUR, TV_PATH, 4 * TB),
    )
    listed = [*instances("tv"), Instance(kind="radarr", name="film", url=film)]
    off = Tools(overrides={"radarr_storage": ToolDefault.DISABLED})
    world = {"tv": tv_world(), "film": tv_world()}
    output, _ = await look_around(db, listed, world, tools=off)
    all_read(output)
    (disk,) = output.free_space
    assert (disk.apps, disk.see, disk.free_bytes) == (["sonarr tv"], "sonarr_storage", 4 * TB)
    assert "radarr film" not in "".join(lines(output.text()))


def answered_no(name: str, at: float) -> Any:
    return row(name, at=at, address=address_of(name), answered=False, space=())


@pytest.mark.parametrize(
    "latest",
    ["did_not_answer", "no_places", "cut_after_a_figure", "another_address"],
)
async def test_an_app_whose_latest_look_has_no_figure_has_no_line(
    db: Database, latest: str
) -> None:
    if latest != "another_address":
        seeded(db, with_space("tv", T0 - 8 * HOUR, TV_PATH, 3 * TB))
    if latest == "did_not_answer":
        seeded(db, answered_no("tv", T0 - HOUR))
    if latest == "no_places":
        seeded(db, row("tv", at=T0 - HOUR, address=address_of("tv"), space=()))
    if latest == "cut_after_a_figure":
        # Older than six hours, so that the mark of a look not given is kept beside it.
        seeded(db, with_space("tv", T0 - 9 * HOUR, TV_PATH, 3 * TB))
    if latest == "another_address":
        seeded(db, with_space("tv", T0 - HOUR, TV_PATH, 3 * TB))
    listed = instances("tv")
    now = T0
    if latest == "cut_after_a_figure":
        now = T0 + 8 * HOUR
        mark = row("tv", at=now - 60, address=address_of("tv"), space=())
        seeded(db, replace(mark, cut=True))
    if latest == "another_address":
        listed = [Instance(kind="sonarr", name="tv", url="http://192.0.2.99:8989")]
        # A look less than six hours old: none is taken at the new address.
    output, _ = await look_around(db, listed, {"tv": tv_world()}, now=now)
    all_read(output)
    assert output.free_space == []
    assert lines(output.text()) == []
    assert "3.0 TB" not in output.text()


async def test_with_snapshots_off_nothing_is_said_of_free_space() -> None:
    output, _ = await look_around(None, instances("tv"), {"tv": tv_world()})
    assert output.free_space == []
    assert lines(output.text()) == []
    assert "free_space" not in output.model_dump(mode="json")


async def test_text_and_structured_part_agree_and_the_answer_fits(db: Database) -> None:
    folders = tuple(place(f"/data/disk{n}", (n + 1) * TB) for n in range(20))
    seeded(db, row("tv", at=T0 - HOUR, address=address_of("tv"), space=folders))
    output, _ = await look_around(db, instances("tv"), {"tv": tv_world()})
    assert [d.free_bytes for d in output.free_space] == [(n + 1) * TB for n in range(10)]
    assert output.free_space_not_shown == 10
    said = lines(output.text())
    assert len(said) == 11
    assert said[-1] == "10 more disks with more free space not shown."
    for disk, line in zip(output.free_space, said, strict=False):
        assert line.startswith(f"{disk.free_bytes / TB:.1f} TB free at ")
    assert _answer_size(output, output.model_dump(mode="json"), None) <= MAX_RESULT_BYTES
    cut = output.first(0)  # what the size limit does: groups go, the disks stay
    assert lines(cut.text()) == said
    assert cut.model_dump(mode="json")["free_space"] == output.model_dump(mode="json")["free_space"]


@pytest.mark.parametrize(
    ("arguments", "expected"),
    [({"instance": "tv4k"}, ["sonarr tv4k"]), ({"kind": "radarr"}, ["radarr film"])],
)
async def test_only_the_disks_of_what_was_asked_for(
    db: Database, arguments: dict[str, Any], expected: list[str]
) -> None:
    film = "http://192.0.2.30:7878"
    with wired():
        address = snapshots.code(film)
    seeded(db, with_space("tv", T0 - HOUR, TV_PATH, 4 * TB))
    seeded(db, with_space("tv4k", T0 - HOUR, FILM_PATH, 4 * TB))
    space = (place(FILM_PATH, 4 * TB),)
    seeded(db, row("film", kind="radarr", at=T0 - HOUR, address=address, space=space))
    listed = [*instances("tv", "tv4k"), Instance(kind="radarr", name="film", url=film)]
    world = {**BOTH, "film": tv_world()}
    output, _ = await look_around(db, listed, world, arguments=arguments)
    all_read(output)
    assert [app for d in output.free_space for app in d.apps] == expected
    assert len(lines(output.text())) == 1


async def test_a_fall_shows_no_figure_of_an_app_whose_storage_tool_is_off(db: Database) -> None:
    seeded(db, with_space("tv", T0 - 25 * HOUR, TV_PATH, 4 * TB))
    off = Tools(overrides={"sonarr_storage": ToolDefault.DISABLED})
    output, _ = await look_around(db, instances("tv"), {"tv": tv_world(free=TB)}, tools=off)
    all_read(output)
    assert output.space_drops == []
    assert "free space down" not in output.text()
    said = output.text() + output.model_dump_json()
    for figure in (str(TB), str(4 * TB), str(3 * TB), "1.0 TB", "4.0 TB"):
        assert figure not in said
    assert output.looks.space_compared == 0


async def test_a_shared_fall_uses_only_the_apps_whose_tool_is_on(db: Database) -> None:
    film = "http://192.0.2.30:7878"
    with wired():
        address = snapshots.code(film)

    def film_row(at: float, free: int) -> Any:
        space = (place(FILM_PATH, free),)
        return row("film", kind="radarr", at=at, address=address, space=space)

    seeded(
        db,
        film_row(T0 - 25 * HOUR, 4 * TB),
        with_space("tv", T0 - 25 * HOUR, TV_PATH, 4 * TB),
        film_row(T0 - HOUR, TB),
        with_space("tv", T0 - HOUR, TV_PATH, TB),
    )
    listed = [*instances("tv"), Instance(kind="radarr", name="film", url=film)]
    off = Tools(overrides={"radarr_storage": ToolDefault.DISABLED})
    world = {"tv": tv_world(), "film": tv_world()}
    output, _ = await look_around(db, listed, world, tools=off)
    all_read(output)
    (drop,) = output.space_drops
    assert (drop.apps, drop.see) == (["sonarr tv"], "sonarr_storage")
    (line,) = [s for s in output.text().split("\n") if s.startswith("  free space down")]
    assert "radarr" not in line


@pytest.mark.parametrize("how", ["error", "timed_out"])
async def test_an_app_this_call_could_not_read_has_no_line(
    db: Database, monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    """Its look is young, so no look is due and nothing is stored of the failure."""
    seeded(db, with_space("tv", T0 - HOUR, TV_PATH, 3 * TB))
    world = tv_world()

    async def never(request: httpx.Request) -> httpx.Response:
        await anyio.sleep(5)
        return httpx.Response(200, json={})

    world["/api/v3/history"] = never if how == "timed_out" else lambda r: httpx.Response(503)
    monkeypatch.setattr(tl, "SOURCE_SECONDS", 0.1)
    output, _ = await look_around(db, instances("tv"), {"tv": world})
    assert output.sources["tv"].state == "not_read"
    assert output.free_space == []
    assert "3.0 TB" not in output.text()


async def test_an_app_whose_history_tool_is_off_keeps_its_line(db: Database) -> None:
    seeded(db, with_space("tv", T0 - HOUR, TV_PATH, 3 * TB))
    off = Tools(overrides={"sonarr_history": ToolDefault.DISABLED})
    output, _ = await look_around(db, instances("tv"), {"tv": tv_world()}, tools=off)
    assert [d.free_bytes for d in output.free_space] == [3 * TB]


async def test_where_the_unanswered_apps_cannot_be_read_no_figure_is_shown(
    db: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    seeded(db, with_space("tv", T0 - HOUR, TV_PATH, 3 * TB))

    def broken(*args: Any) -> Any:
        raise DatabaseError("fixture")

    monkeypatch.setattr(Database, "snapshot_unanswered", broken)
    output, _ = await look_around(db, instances("tv"), {"tv": tv_world()})
    assert output.looks.state == "compared"
    assert output.free_space == []
    assert lines(output.text()) == []


async def test_two_folders_of_one_app_with_figures_that_agree_are_probably_one_disk(
    db: Database,
) -> None:
    space = (place(TV_PATH, 4 * TB), place(FILM_PATH, 4 * TB + GB))
    seeded(db, row("tv", at=T0 - HOUR, address=address_of("tv"), space=space))
    output, _ = await look_around(db, instances("tv"), {"tv": tv_world()})
    (disk,) = output.free_space
    assert disk.probably_one_disk
    assert "probably one disk, sonarr tv (" in lines(output.text())[0]


async def test_one_folder_alone_is_not_said_to_be_probably_one_disk(db: Database) -> None:
    seeded(db, with_space("tv", T0 - HOUR, TV_PATH, 4 * TB))
    output, _ = await look_around(db, instances("tv"), {"tv": tv_world()})
    assert [d.probably_one_disk for d in output.free_space] == [False]
    assert "probably" not in lines(output.text())[0]


async def test_of_two_sonarrs_only_the_one_that_fails_loses_its_line(db: Database) -> None:
    seeded(db, with_space("tv", T0 - HOUR, TV_PATH, 4 * TB))
    seeded(db, with_space("tv4k", T0 - HOUR, FILM_PATH, TB))
    broken = {**tv_world(), "/api/v3/history": lambda r: httpx.Response(503)}
    world = {"tv": broken, "tv4k": tv_world()}
    output, _ = await look_around(db, instances("tv", "tv4k"), world)
    assert output.sources["tv"].state == "not_read"
    assert [d.apps for d in output.free_space] == [["sonarr tv4k"]]


async def test_two_folders_of_one_app_that_fell_alike_are_probably_one_disk(
    db: Database,
) -> None:
    def looked(at: float, free: int) -> Any:
        space = (place(TV_PATH, free), place(FILM_PATH, free + GB))
        return row("tv", at=at, address=address_of("tv"), space=space)

    seeded(db, looked(T0 - 25 * HOUR, 4 * TB), looked(T0 - HOUR, TB))
    output, _ = await look_around(db, instances("tv"), {"tv": tv_world()})
    (drop,) = output.space_drops
    assert drop.probably_one_disk
    (line,) = [s for s in output.text().split("\n") if s.startswith("  free space down")]
    assert "probably one disk, sonarr tv (" in line


async def test_one_folder_that_fell_is_not_said_to_be_probably_one_disk(db: Database) -> None:
    seeded(db, with_space("tv", T0 - 25 * HOUR, TV_PATH, 4 * TB))
    output, _ = await look_around(db, instances("tv"), {"tv": tv_world(free=TB)})
    assert [d.probably_one_disk for d in output.space_drops] == [False]
    assert "probably" not in output.text()


@pytest.mark.parametrize(
    ("off", "compared", "unsaid"),
    [
        pytest.param([], "and free space for Sonarr and Radarr.", [], id="all-on"),
        pytest.param(
            ["radarr"],
            "and free space for Sonarr.",
            ["not compared for Radarr: radarr_storage is switched off"],
            id="some-on",
        ),
        pytest.param(
            ["sonarr", "radarr"],
            "for each app.",
            ["not compared for Sonarr and Radarr: sonarr_storage and radarr_storage are"],
            id="none-on",
        ),
    ],
)
async def test_what_is_said_to_be_compared_is_what_was(
    db: Database, off: list[str], compared: str, unsaid: list[str]
) -> None:
    film = "http://192.0.2.30:7878"
    with wired():
        address = snapshots.code(film)

    def film_row(at: float) -> Any:
        space = (place(FILM_PATH, TB),)
        return row("film", kind="radarr", at=at, address=address, space=space)

    seeded(
        db,
        film_row(T0 - 25 * HOUR),
        with_space("tv", T0 - 25 * HOUR, TV_PATH, 4 * TB),
        film_row(T0 - HOUR),
        with_space("tv", T0 - HOUR, TV_PATH, 4 * TB),
    )
    listed = [*instances("tv"), Instance(kind="radarr", name="film", url=film)]
    tools = Tools(overrides={f"{kind}_storage": ToolDefault.DISABLED for kind in off})
    world = {"tv": tv_world(), "film": tv_world()}
    output, _ = await look_around(db, listed, world, tools=tools)
    said = output.not_compared
    assert compared in said
    assert said in output.text()
    assert "Lidarr" not in said  # not set up
    for words in unsaid:
        assert words in said
    assert ("switched off" in said) is bool(off)


async def test_with_snapshots_off_no_free_space_is_said_to_be_compared() -> None:
    output, _ = await look_around(None, instances("tv"), {"tv": tv_world()})
    assert output.not_compared == tl.NOT_COMPARED_OFF
    assert tl.NOT_COMPARED_OFF in output.text()
