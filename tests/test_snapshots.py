"""The snapshots of the apps (#537): what is kept and what never is, how often, for how long, and
what ``stack_timeline`` says from them."""

from __future__ import annotations

import hashlib
import threading
from collections.abc import Callable
from datetime import timedelta
from pathlib import Path
from typing import Any

import httpx
import pytest
from kind_harness import TEST_SECRET, FakeContext
from test_stack_health_warnings import STATUS, Context, check, sonarr
from test_stack_timeline import INSTANCES, NOW, others
from test_web_instances import Site
from test_web_settings import save

from mcparr import download_code, person_code, snapshots
from mcparr.config import EnvReference, Instance
from mcparr.db import SNAPSHOT_GAP_SECONDS, Database, DatabaseError, SnapshotRow
from mcparr.kinds import KINDS
from mcparr.kinds.kuma import KUMA
from mcparr.snapshots import Look, Snapshots
from mcparr.tools.stack import StackHealth, StackSources, stack_health_tool
from mcparr.tools.timeline import StackTimeline, stack_timeline_tool

pytestmark = pytest.mark.anyio

HOUR = 3600.0
T0 = NOW.timestamp()
SINCE = (NOW - timedelta(hours=6)).timestamp()
ADDRESS = "http://192.0.2.10:8989"


def wired(secret: bytes = TEST_SECRET) -> Any:
    return snapshots.deriving(secret)


def look(
    name: str = "tv",
    *,
    kind: str = "sonarr",
    answered: bool = True,
    version: str | None = "4.0.8",
    warnings: int | None = 0,
    errors: int | None = 0,
    texts: tuple[str, ...] = (),
    address: str = ADDRESS,
) -> Look:
    return Look(kind, name, address, answered, version, warnings, errors, texts)


def row(
    name: str = "tv",
    *,
    at: float,
    kind: str = "sonarr",
    answered: bool = True,
    version: str | None = "4.0.8",
    warnings: int | None = 0,
    errors: int | None = 0,
    codes: tuple[str, ...] = (),
    address: str = "a1",
    space: tuple[str, ...] = (),
) -> SnapshotRow:
    return SnapshotRow(kind, name, at, answered, version, warnings, errors, codes, address, space)


@pytest.fixture
def db(tmp_path: Path) -> Database:
    return Database(tmp_path / "mcparr.db")


def count(db: Database) -> int:
    return sum(
        len(v)
        for v in (
            [r for r in pair if r is not None]
            for pair in db.snapshot_looks({("sonarr", "tv")}, 1e12).values()
        )
        if v
    )


def stored(db: Database, kind: str = "sonarr", instance: str = "tv") -> list[float]:
    import sqlite3

    with sqlite3.connect(db.path) as conn:
        found = conn.execute(
            "SELECT taken FROM app_snapshot WHERE kind = ? AND instance = ? ORDER BY taken",
            (kind, instance),
        ).fetchall()
    return [float(r[0]) for r in found]


# --- how often, how long, which instances ---------------------------------------------------------


def test_an_instance_is_kept_at_most_once_in_six_hours(db: Database) -> None:
    assert db.snapshot_take([row(at=T0)], now=T0) == 1
    assert db.snapshot_take([row(at=T0 + HOUR)], now=T0 + HOUR) == 0
    assert db.snapshot_take([row(at=T0 + SNAPSHOT_GAP_SECONDS - 1)], now=T0 + 6 * HOUR) == 0
    assert db.snapshot_take([row(at=T0 + SNAPSHOT_GAP_SECONDS)], now=T0 + 6 * HOUR) == 1
    assert stored(db) == [T0, T0 + SNAPSHOT_GAP_SECONDS]


def test_a_look_dated_before_the_last_is_not_kept(db: Database) -> None:
    db.snapshot_take([row(at=T0)], now=T0)
    assert db.snapshot_take([row(at=T0 - 10 * HOUR)], now=T0) == 0


def test_two_calls_at_once_keep_one(db: Database) -> None:
    results: list[int] = []

    def call() -> None:
        results.append(db.snapshot_take([row(at=T0)], now=T0))

    threads = [threading.Thread(target=call) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert sum(results) == 1
    assert stored(db) == [T0]


def test_each_instance_has_its_own_six_hours(db: Database) -> None:
    kept = db.snapshot_take([row("tv", at=T0), row("film", at=T0, kind="radarr")], now=T0)
    assert kept == 2


def test_a_look_is_kept_thirty_days(db: Database) -> None:
    db.snapshot_take([row(at=T0)], now=T0)
    later = T0 + 30 * 86400 + 1
    db.snapshot_take([row("film", kind="radarr", at=later)], now=later)
    assert stored(db) == []
    assert stored(db, "radarr", "film") == [later]


def test_a_look_at_another_address_replaces_the_older_ones(db: Database) -> None:
    db.snapshot_take([row(at=T0, address="a1")], now=T0)
    db.snapshot_take([row(at=T0 + 7 * HOUR, address="a2")], now=T0 + 7 * HOUR)
    assert stored(db) == [T0 + 7 * HOUR]


def test_an_instance_that_was_removed_or_renamed_is_gone(db: Database) -> None:
    db.snapshot_take([row("tv", at=T0), row("film", kind="radarr", at=T0)], now=T0)
    db.snapshot_keep({("sonarr", "tv")}, now=T0, enabled=True)
    assert stored(db, "radarr", "film") == []
    assert stored(db) == [T0]
    db.snapshot_keep({("sonarr", "tv2")}, now=T0, enabled=True)  # renamed
    assert stored(db) == []


def test_turned_off_deletes_everything(db: Database) -> None:
    db.snapshot_take([row("tv", at=T0)], now=T0)
    db.snapshot_keep({("sonarr", "tv")}, now=T0, enabled=False)
    assert stored(db) == []


def test_the_prune_drops_looks_past_thirty_days_too(db: Database) -> None:
    db.snapshot_take([row(at=T0)], now=T0)
    db.snapshot_keep({("sonarr", "tv")}, now=T0 + 31 * 86400, enabled=True)
    assert stored(db) == []


# --- what is in the file --------------------------------------------------------------------------

TITLE = "Zeta Quartz Nebula (2019) 1080p"
PATH = "/data/media/Private Archive/Zeta Quartz"
MESSAGE = "Indexer Rutabaga4242 is unavailable: https://tracker.example.test/api?apikey=hunter2"
ODD_VERSION = "9.9.9 unreleased-build-of-Zeta"


async def test_the_database_file_holds_no_title_name_path_or_message(
    db: Database, tmp_path: Path
) -> None:
    store = Snapshots(db, clock=lambda: T0)
    texts = (
        f"warning\x00{TITLE}\x00{MESSAGE}",
        f"error\x00{PATH}\x00{TITLE}",
    )
    with wired():
        await store.take([look(version=ODD_VERSION, warnings=1, errors=1, texts=texts)])
        # the keyed code, to look for it as a plain hash would be looked for
        coded = snapshots.code(texts[0])
    forbidden = [TITLE, PATH, MESSAGE, ODD_VERSION, "Rutabaga4242", "hunter2", "Zeta", "Quartz"]
    forbidden += [hashlib.sha256(t.encode()).hexdigest() for t in (*texts, ODD_VERSION, MESSAGE)]
    forbidden += [hashlib.md5(t.encode(), usedforsecurity=False).hexdigest() for t in texts]
    seen = b""
    for path in tmp_path.iterdir():  # the file, its WAL and its shared memory
        if path.name.startswith("mcparr.db"):
            seen += path.read_bytes()
    assert coded.encode() in seen  # it is there, so the search is of the right file
    for value in forbidden:
        assert value.encode() not in seen, value
        assert value.lower().encode() not in seen.lower(), value


async def test_a_version_that_is_no_version_is_kept_as_a_keyed_code(db: Database) -> None:
    store = Snapshots(db, clock=lambda: T0)
    with wired():
        await store.take([look(version=ODD_VERSION)])
        found = db.snapshot_looks({("sonarr", "tv")}, T0)[("sonarr", "tv")][0]
        assert found is not None
        assert found.version == "h:" + snapshots.code(ODD_VERSION)


def test_a_plain_version_is_kept_as_it_is() -> None:
    with wired():
        for version in ("4.0.8", "4.0.20.3014", "2.3.1-beta1", "1.40.0+build5"):
            assert snapshots.version_of(version) == version
        assert snapshots.version_of(None) is None


def test_a_leading_v_is_no_part_of_a_version() -> None:
    with wired():
        assert snapshots.version_of("v2.19.2") == "2.19.2"
        assert snapshots.version_of("V1.0") == "1.0"
        assert snapshots.version_of("v2.19.2") == snapshots.version_of("2.19.2")
        # only a "v" before digits: another word is still a keyed code
        assert str(snapshots.version_of("version 2")).startswith("h:")
        assert str(snapshots.version_of("v")).startswith("h:")


async def test_v2_19_2_to_2_19_2_is_no_change_and_v2_19_2_to_v2_19_3_names_both(
    db: Database,
) -> None:
    with wired():
        same = (snapshots.version_of("v2.19.2"), snapshots.version_of("2.19.2"))
        new = (snapshots.version_of("v2.19.2"), snapshots.version_of("v2.19.3"))
    seeded(db, row(at=EARLY, version=same[0]), row(at=LATE, version=same[1]))
    assert (await timeline(db)).app_changes == []
    other = db.path.parent / "other.db"
    changed = Database(other)
    seeded(changed, row(at=EARLY, version=new[0]), row(at=LATE, version=new[1]))
    [change] = (await timeline(changed)).app_changes
    assert (change.before, change.after) == ("2.19.2", "2.19.3")


def test_a_code_is_keyed_by_the_installations_secret() -> None:
    with wired(TEST_SECRET):
        mine = snapshots.code("Indexers unavailable")
    with wired(bytes(reversed(TEST_SECRET))):
        other = snapshots.code("Indexers unavailable")
    assert mine != other
    assert mine.startswith("sc-")
    for plain in ("Indexers unavailable",):
        assert hashlib.sha256(plain.encode()).hexdigest()[:9] not in mine
    # not a person's code, nor a download's
    with person_code.deriving(TEST_SECRET), download_code.deriving(TEST_SECRET), wired():
        assert person_code.code("plex", 12345) != mine
        assert download_code.code("Indexers unavailable") != mine.replace("sc-", "dl-")


def test_a_code_outside_a_call_is_an_error() -> None:
    with pytest.raises(RuntimeError):
        snapshots.code("x")


# --- stack_health fills it ------------------------------------------------------------------------


def apps(*, warnings: list[dict[str, str]] | None = None) -> dict[str, tuple[str, Any]]:
    return {"tv": ("sonarr", sonarr(warnings if warnings is not None else []))}


async def health(
    db: Database,
    *,
    now: float,
    warnings: list[dict[str, str]] | None = None,
    store: Any = None,
    keep: bool = True,
    answer: Callable[..., Any] | None = None,
) -> tuple[StackHealth, Context]:
    world = apps(warnings=warnings)
    if answer is not None:
        world = {"tv": ("sonarr", answer)}
    context = Context(
        {n: KINDS[k] for n, (k, _) in world.items()}, {n: a for n, (_, a) in world.items()}
    )
    listed = [
        Instance(
            kind="sonarr", name="tv", url=ADDRESS, credential={"api_key": EnvReference(env="K")}
        )
    ]
    chosen = store if store is not None else (Snapshots(db, clock=lambda: now) if keep else None)
    spec = stack_health_tool(
        StackSources(lambda: listed, KINDS, lambda: [], lambda: None, snapshots=lambda: chosen)
    )
    with wired():
        output = await spec.run(context, spec.input_model())
    assert isinstance(output, StackHealth)
    return output, context


async def test_a_health_call_keeps_a_look_and_a_second_within_six_hours_does_not(
    db: Database,
) -> None:
    await health(db, now=T0, warnings=[check("warning", "Indexers unavailable")])
    await health(db, now=T0 + HOUR)
    assert stored(db) == [T0]
    await health(db, now=T0 + 7 * HOUR)
    assert stored(db) == [T0, T0 + 7 * HOUR]
    first = db.snapshot_looks({("sonarr", "tv")}, T0)[("sonarr", "tv")][0]
    assert first is not None
    assert (first.answered, first.version, first.warnings, first.errors) == (
        True,
        STATUS["version"],
        1,
        0,
    )
    assert len(first.codes) == 1
    assert first.codes[0].startswith("sc-")


async def test_a_health_call_adds_only_the_root_folders_and_only_when_a_look_is_due(
    db: Database,
) -> None:
    _, without = await health(db, now=T0, keep=False)
    _, first = await health(db, now=T0)
    _, soon = await health(db, now=T0 + HOUR)
    _, later = await health(db, now=T0 + 7 * HOUR)
    assert sorted(first.paths) == sorted([*without.paths, "/api/v3/rootfolder"])
    assert sorted(soon.paths) == sorted(without.paths)
    assert sorted(later.paths) == sorted([*without.paths, "/api/v3/rootfolder"])
    assert stored(db) == [T0, T0 + 7 * HOUR]


async def test_the_answer_is_the_same_with_or_without_the_store(db: Database) -> None:
    kept, _ = await health(db, now=T0, warnings=[check("error", "Disk full")])
    plain, _ = await health(db, now=T0, warnings=[check("error", "Disk full")], keep=False)
    assert kept.model_dump() == plain.model_dump()
    assert kept.text() == plain.text()


class Broken:
    async def due(self, instances: Any) -> set[tuple[str, str]]:
        return set()

    async def take(self, looks: Any) -> int:
        raise DatabaseError("database error: OperationalError SQLITE_BUSY")


async def test_a_store_that_raises_never_costs_the_answer(db: Database) -> None:
    good, _ = await health(db, now=T0, keep=False)
    broken, _ = await health(db, now=T0, store=Broken())
    assert broken.text() == good.text()


async def test_a_locked_database_is_logged_and_the_answer_stands(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    gone = Database(tmp_path / "mcparr.db")
    gone.path.unlink()
    (tmp_path / "mcparr.db-wal").unlink(missing_ok=True)
    gone.path.mkdir()  # a database that cannot be opened
    good, _ = await health(gone, now=T0, keep=False)
    answer, _ = await health(gone, now=T0)
    assert answer.text() == good.text()
    assert "snapshots were not" in caplog.text


async def test_without_the_installations_key_no_look_is_taken_and_the_answer_stands(
    db: Database,
) -> None:
    store = Snapshots(db, clock=lambda: T0)
    assert await store.take([look(texts=("warning\x00s\x00t",))]) == 0
    assert stored(db) == []


async def test_an_app_that_did_not_answer_is_a_look_with_no_version_or_counts(
    db: Database,
) -> None:
    def down(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503)

    await health(db, now=T0, answer=down)
    found = db.snapshot_looks({("sonarr", "tv")}, T0)[("sonarr", "tv")][0]
    assert found is not None
    assert (found.answered, found.version, found.warnings, found.errors, found.codes) == (
        False,
        None,
        None,
        None,
        (),
    )


async def test_a_list_that_was_not_read_is_no_count(db: Database) -> None:
    await health(db, now=T0, answer=sonarr(500))
    found = db.snapshot_looks({("sonarr", "tv")}, T0)[("sonarr", "tv")][0]
    assert found is not None
    assert found.answered is True
    assert (found.warnings, found.errors) == (None, None)


async def test_with_the_setting_off_nothing_is_kept(db: Database) -> None:
    await health(db, now=T0, keep=False)
    assert stored(db) == []


async def test_with_no_store_given_the_default_keeps_nothing() -> None:
    default = StackSources(lambda: [], KINDS, lambda: [], lambda: None)
    assert default.snapshots() is None


# --- stack_timeline compares ----------------------------------------------------------------------


def seeded(db: Database, *rows: SnapshotRow) -> None:
    # Oldest first: a look dated after the time it is taken at is from a wrong clock, and goes.
    for each in sorted(rows, key=lambda r: r.taken):
        assert db.snapshot_take([each], now=each.taken) == 1, each  # none dropped by the gap


async def timeline(
    db: Database | None,
    *,
    store: Any = None,
    arguments: dict[str, Any] | None = None,
) -> StackTimeline:
    chosen = (
        store
        if store is not None
        else (Snapshots(db, clock=lambda: T0) if db is not None else None)
    )
    spec = stack_timeline_tool(
        StackSources(lambda: INSTANCES, KINDS, list, snapshots=lambda: chosen),
        clock=lambda: NOW,
    )
    context = FakeContext(KUMA, spec, {}, instances=(), others=others())
    model = spec.input_model.model_validate({"since": "6h", **(arguments or {})})
    with download_code.deriving(TEST_SECRET), person_code.deriving(TEST_SECRET):
        output = await spec.run(context, model)
    assert isinstance(output, StackTimeline)
    assert output.text()
    return output


def skipped(output: StackTimeline) -> dict[str, list[str]]:
    return {s.why: s.instances for s in output.looks.skipped}


def said(output: StackTimeline) -> str:
    """The text, which must hold every sentence of the notes too."""
    for note in output.own_notes():
        assert note in output.text()
    return output.text()


EARLY = SINCE - 600  # ten minutes before the window began
LATE = T0 - 300


async def test_a_version_that_changed_says_both_versions_and_both_times(db: Database) -> None:
    seeded(
        db,
        row(at=EARLY, version="4.0.8"),
        row(at=LATE, version="4.0.9"),
        row("film", kind="radarr", at=EARLY, version="5.0.0"),
        row("film", kind="radarr", at=LATE, version="5.0.0"),
    )
    output = await timeline(db)
    [change] = output.app_changes
    assert (change.kind, change.instance, change.what) == ("sonarr", "tv", "version_changed")
    assert (change.before, change.after) == ("4.0.8", "4.0.9")
    assert change.earlier_minutes_before_since == 10
    assert change.earlier == "2026-12-25T01:50:00Z"
    assert change.later == "2026-12-25T07:55:00Z"
    text = said(output)
    assert "version changed: sonarr tv 4.0.8 to 4.0.9" in text
    assert (
        "Between the looks at 2026-12-25 01:50Z (10 min before the window) and 2026-12-25 07:55Z:"
    ) in text
    assert output.looks.compared == 2


async def test_a_version_that_went_back_is_said_so(db: Database) -> None:
    seeded(db, row(at=EARLY, version="4.0.10"), row(at=LATE, version="4.0.9"))
    [change] = (await timeline(db)).app_changes
    assert change.what == "version_went_back"
    assert (change.before, change.after) == ("4.0.10", "4.0.9")


async def test_versions_compare_as_numbers_not_text(db: Database) -> None:
    seeded(db, row(at=EARLY, version="4.0.9"), row(at=LATE, version="4.0.10"))
    [change] = (await timeline(db)).app_changes
    assert change.what == "version_changed"


async def test_a_version_that_is_no_version_changed_without_saying_which(db: Database) -> None:
    seeded(db, row(at=EARLY, version="h:sc-aaaaaaaaa"), row(at=LATE, version="h:sc-bbbbbbbbb"))
    [change] = (await timeline(db)).app_changes
    assert change.what == "version_changed"
    assert (change.before, change.after) == (None, None)


async def test_new_and_gone_warnings_are_counted_never_worded(db: Database) -> None:
    seeded(
        db,
        row(at=EARLY, warnings=2, codes=("sc-aaaaaaaaa", "sc-bbbbbbbbb")),
        row(at=LATE, warnings=3, codes=("sc-bbbbbbbbb", "sc-ccccccccc", "sc-ddddddddd")),
    )
    output = await timeline(db)
    by = {c.what: c for c in output.app_changes}
    assert by["warnings_new"].count == 2
    assert by["warnings_cleared"].count == 1
    text = said(output)
    assert "warnings new: sonarr tv (2)" in text
    assert "warnings gone: sonarr tv (1)" in text
    assert "sc-" not in text
    assert "sc-" not in str(output.model_dump())


async def test_an_app_that_stopped_answering_is_said(db: Database) -> None:
    seeded(
        db,
        row(at=EARLY, version="4.0.8"),
        row(at=LATE, answered=False, version=None, warnings=None, errors=None),
    )
    output = await timeline(db)
    assert [c.what for c in output.app_changes] == ["stopped_answering"]
    assert "stopped answering" in said(output)


async def test_an_app_that_answers_again_is_said_and_nothing_else_is_compared(
    db: Database,
) -> None:
    seeded(
        db,
        row(at=EARLY, answered=False, version=None, warnings=None, errors=None),
        row(at=LATE, version="4.0.9", warnings=1, codes=("sc-aaaaaaaaa",)),
    )
    assert [c.what for c in (await timeline(db)).app_changes] == ["answering_again"]


async def test_a_list_not_read_in_one_look_says_nothing_of_warnings(db: Database) -> None:
    seeded(
        db,
        row(at=EARLY, warnings=None, errors=None),
        row(at=LATE, warnings=2, codes=("sc-aaaaaaaaa", "sc-bbbbbbbbb")),
    )
    assert (await timeline(db)).app_changes == []


async def test_nothing_changed_is_said_only_for_what_was_compared(db: Database) -> None:
    seeded(db, row(at=EARLY), row(at=LATE))
    output = await timeline(db)
    assert output.app_changes == []
    assert output.looks.compared == 1
    text = said(output)
    assert "Compared with their snapshots: no version differs (1 app); " in text
    assert "no warning differs (1 app); none stopped or began answering (1 app)." in text
    # the other six instances have no look at all: they are named, not called unchanged
    assert skipped(output)["no_earlier_look"]
    assert "sonarr tv" not in " ".join(skipped(output)["no_earlier_look"])
    assert "Not compared, no look at or before the start of the window" in text


async def test_with_no_looks_nothing_is_said_to_be_unchanged(db: Database) -> None:
    output = await timeline(db)
    assert output.looks.state == "compared"
    assert output.looks.compared == 0
    text = said(output)
    assert "no version, warning or answering differs" not in text
    assert "Not compared, no look at or before the start of the window" in text


async def test_the_nearest_look_at_or_before_since_is_the_one_compared(db: Database) -> None:
    seeded(
        db,
        row(at=SINCE - 20 * HOUR, version="1.0.0"),
        row(at=SINCE - 8 * HOUR, version="4.0.8"),
        row(at=SINCE - 2 * HOUR, version="4.0.9"),
        row(at=LATE, version="4.0.10"),
    )
    [change] = (await timeline(db)).app_changes
    assert (change.before, change.after) == ("4.0.9", "4.0.10")
    assert change.earlier_minutes_before_since == 120


async def test_a_look_exactly_at_since_counts(db: Database) -> None:
    seeded(db, row(at=SINCE, version="4.0.8"), row(at=T0, version="4.0.9"))
    [change] = (await timeline(db)).app_changes
    assert change.earlier_minutes_before_since == 0


async def test_an_earlier_look_more_than_twice_the_window_old_is_not_used(db: Database) -> None:
    seeded(db, row(at=SINCE - 12 * HOUR - 1, version="4.0.8"), row(at=LATE, version="4.0.9"))
    output = await timeline(db)
    assert output.app_changes == []
    assert skipped(output)["earlier_too_old"] == ["sonarr tv"]
    assert "twice the window" in said(output)


async def test_an_earlier_look_just_inside_twice_the_window_is_used(db: Database) -> None:
    seeded(db, row(at=SINCE - 12 * HOUR, version="4.0.8"), row(at=LATE, version="4.0.9"))
    assert len((await timeline(db)).app_changes) == 1


async def test_with_no_look_after_the_early_one_nothing_is_compared(db: Database) -> None:
    seeded(db, row(at=EARLY))
    output = await timeline(db)
    assert skipped(output)["no_later_look"] == ["sonarr tv"]
    assert output.looks.compared == 0
    assert "no look after that one" in said(output)


async def test_an_address_that_changed_is_not_compared(db: Database) -> None:
    seeded(db, row(at=EARLY, address="a1", version="4.0.8"))
    # a look at the other address replaces the old ones when it is kept, so seed both by hand
    import sqlite3

    with sqlite3.connect(db.path) as conn:
        conn.execute(
            "INSERT INTO app_snapshot VALUES ('sonarr','tv',?,1,'4.0.9',0,0,'','a2','',0,NULL)",
            (LATE,),
        )
    output = await timeline(db)
    assert output.app_changes == []
    assert skipped(output)["address_changed"] == ["sonarr tv"]


async def test_an_address_change_through_the_store_leaves_no_old_look_to_compare(
    db: Database,
) -> None:
    store = Snapshots(db, clock=lambda: EARLY)
    with wired():
        await store.take([look(version="4.0.8", address="http://192.0.2.10:8989")])
        store2 = Snapshots(db, clock=lambda: LATE)
        await store2.take([look(version="9.9.9", address="http://192.0.2.99:8989")])
    output = await timeline(db)
    assert output.app_changes == []
    assert "sonarr tv" in skipped(output)["no_earlier_look"]


async def test_narrowing_to_one_app_compares_only_it(db: Database) -> None:
    seeded(
        db,
        row(at=EARLY, version="4.0.8"),
        row(at=LATE, version="4.0.9"),
        row("film", kind="radarr", at=EARLY, version="5.0.0"),
        row("film", kind="radarr", at=LATE, version="5.0.1"),
    )
    output = await timeline(db, arguments={"instance": "film"})
    assert [(c.instance, c.what) for c in output.app_changes] == [("film", "version_changed")]


async def test_with_snapshots_off_it_says_so_and_compares_nothing(db: Database) -> None:
    seeded(db, row(at=EARLY, version="4.0.8"), row(at=LATE, version="4.0.9"))
    output = await timeline(None)
    assert output.looks.state == "off"
    assert output.app_changes == []
    assert "switched off in the settings" in output.not_compared
    text = said(output)
    assert "snapshots are switched off" in text
    assert "no version, warning or answering differs" not in text


class Unreadable:
    async def due(self, instances: Any) -> set[tuple[str, str]]:
        return set()

    async def looks(self, instances: Any, at: float) -> None:
        return None


async def test_a_database_that_cannot_be_read_is_said(db: Database) -> None:
    output = await timeline(None, store=Unreadable())
    assert output.looks.state == "unavailable"
    assert "could not be read" in output.not_compared
    assert "could not be read" in said(output)


async def test_what_is_still_not_compared_is_named_beside_the_comparison(db: Database) -> None:
    output = await timeline(db)
    assert "Not compared: anything else an app reports." in output.not_compared
    assert "free space" not in output.not_compared  # no look here holds any
    assert output.not_compared in output.own_notes()


async def test_many_changes_are_cut_and_the_rest_counted(db: Database) -> None:
    names = [Instance(kind="sonarr", name=f"zq{n:02d}", url=ADDRESS) for n in range(25)]
    with snapshots.deriving(TEST_SECRET):
        here = snapshots.code(ADDRESS)
    seeded(
        db,
        *(row(i.name, at=EARLY, version="4.0.8", address=here) for i in names),
        *(row(i.name, at=LATE, version="4.0.9", address=here) for i in names),
    )
    spec = stack_timeline_tool(
        StackSources(lambda: names, KINDS, list, snapshots=lambda: Snapshots(db, clock=lambda: T0)),
        clock=lambda: NOW,
    )
    world = {i.name: others()["tv"] for i in names}
    context = FakeContext(KUMA, spec, {}, instances=(), others=world)
    with download_code.deriving(TEST_SECRET), person_code.deriving(TEST_SECRET):
        output = await spec.run(context, spec.input_model.model_validate({"since": "6h"}))
    assert isinstance(output, StackTimeline)
    assert len(output.app_changes) == 20
    assert output.app_changes_not_shown == 5
    assert "5 more changes not shown: version changed 5." in said(output)


async def test_a_change_behind_the_cut_is_never_said_not_to_exist(db: Database) -> None:
    """An evening of updates: 24 new versions, and one app with a new warning. Nothing in the
    notes may say that no warning differs, and the text says the looks' times once."""
    names = [Instance(kind="sonarr", name=f"zq{n:02d}", url=ADDRESS) for n in range(25)]
    with snapshots.deriving(TEST_SECRET):
        here = snapshots.code(ADDRESS)
    seeded(
        db,
        *(row(i.name, at=EARLY, version="4.0.8", address=here) for i in names),
        *(row(i.name, at=LATE, version="4.0.9", address=here) for i in names[:-1]),
        row("zq24", at=LATE, version="4.0.9", address=here, warnings=1, codes=("w",)),
    )
    spec = stack_timeline_tool(
        StackSources(lambda: names, KINDS, list, snapshots=lambda: Snapshots(db, clock=lambda: T0)),
        clock=lambda: NOW,
    )
    context = FakeContext(
        KUMA, spec, {}, instances=(), others={i.name: others()["tv"] for i in names}
    )
    with download_code.deriving(TEST_SECRET), person_code.deriving(TEST_SECRET):
        output = await spec.run(context, spec.input_model.model_validate({"since": "6h"}))
    assert isinstance(output, StackTimeline)
    assert output.looks.changes == {"warnings_new": 1, "version_changed": 25}
    assert output.app_changes[0].what == "warnings_new"
    assert "no warning differs" not in said(output)
    assert "no version differs" not in said(output)
    assert output.text().count("Between the looks at") == 1
    # The notes speak of what was found, not of what is listed.
    without = output.model_copy(
        update={"app_changes": [c for c in output.app_changes if c.what != "warnings_new"]}
    )
    assert "no warning differs" not in " ".join(StackTimeline._looks_notes(without))


async def test_the_timeline_itself_still_writes_nothing(db: Database) -> None:
    seeded(db, row(at=EARLY), row(at=LATE))
    before = stored(db)
    await timeline(db)
    assert stored(db) == before


# --- the switch -----------------------------------------------------------------------------------


@pytest.fixture
def site(tmp_path: Path) -> Site:
    return Site(tmp_path)


async def test_the_setting_is_on_by_default_and_saving_it_off_deletes_at_once(site: Site) -> None:
    assert site.runtime().config.server.keep_snapshots is True
    site.db.snapshot_take([row(at=T0)], now=T0)
    async with site.client() as c:
        # a save that leaves it on keeps them
        assert (await save(c, {"log_level": "debug"})).status_code == 200
        assert stored(site.db) == [T0]
        response = await save(c, {"keep_snapshots": False})
    assert response.status_code == 200
    assert response.json()["server"]["keep_snapshots"] is False
    assert site.runtime().config.server.keep_snapshots is False
    assert stored(site.db) == []


async def test_turned_on_again_it_keeps_what_comes_after(site: Site) -> None:
    async with site.client() as c:
        await save(c, {"keep_snapshots": False})
        await save(c, {"keep_snapshots": True})
    site.db.snapshot_take([row(at=T0)], now=T0)
    assert stored(site.db) == [T0]


async def test_what_stopped_answering_is_never_behind_the_cut(db: Database) -> None:
    names = [Instance(kind="sonarr", name=f"zq{n:02d}", url=ADDRESS) for n in range(25)]
    with snapshots.deriving(TEST_SECRET):
        here = snapshots.code(ADDRESS)
    seeded(
        db,
        *(row(i.name, at=EARLY, version="4.0.8", address=here) for i in names),
        *(
            row(i.name, at=LATE, version="4.0.9", answered=i.name != "zq24", address=here)
            for i in names
        ),
    )
    spec = stack_timeline_tool(
        StackSources(lambda: names, KINDS, list, snapshots=lambda: Snapshots(db, clock=lambda: T0)),
        clock=lambda: NOW,
    )
    context = FakeContext(
        KUMA, spec, {}, instances=(), others={i.name: others()["tv"] for i in names}
    )
    with download_code.deriving(TEST_SECRET), person_code.deriving(TEST_SECRET):
        output = await spec.run(context, spec.input_model.model_validate({"since": "6h"}))
    assert isinstance(output, StackTimeline)
    assert output.app_changes[0].what == "stopped_answering"
    assert output.app_changes[0].instance == "zq24"


async def test_a_version_kept_as_a_code_before_is_not_a_change(db: Database) -> None:
    seeded(db, row(at=EARLY, version="h:sc-aaaaaaaaa"), row(at=LATE, version="2.19.2"))
    assert (await timeline(db)).app_changes == []
