"""The count a cut gives of the rows that follow (#585) is said only by a tool that has shown
that its ``total`` counts the rows ``offset`` counts. Real tools are walked page by page, also
with a filter, and the number is compared with the rows that really follow."""

from __future__ import annotations

import json
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from kind_harness import call
from sabnzbd_fixtures import FakeSab, hist, slot
from test_answers_that_fit import specs
from test_kind_lidarr import ALBUM as LIDARR_ALBUM
from test_kind_nzbget import entry as nzbget_entry
from test_kind_nzbget import run as nzbget_run
from test_kind_sonarr import EPISODE
from test_read_on_every_tool import CASES, PAGE, Case, expected, keys_in, paged, token

from mcparr.kinds.lidarr import LIDARR
from mcparr.kinds.sabnzbd import SABNZBD
from mcparr.kinds.sonarr import SONARR
from mcparr.tools.fit import _following
from mcparr.tools.registry import ToolOutput

pytestmark = pytest.mark.anyio

# The tools that say it, each walked below with no filter or with one. A tool is not in this
# list until someone has shown that its total and its offset count the same rows.
SAYS_IT = frozenset(
    {
        "sonarr_queue", "radarr_queue", "lidarr_queue",
        "sonarr_missing", "radarr_missing", "lidarr_missing",
        "sonarr_history", "radarr_history", "lidarr_history",
        "sabnzbd_queue", "sabnzbd_history", "nzbget_queue", "nzbget_history",
        "docker_containers",
    }
)  # fmt: skip

Run = Callable[[int, dict[str, Any]], Awaitable[ToolOutput]]


def says_it() -> frozenset[str]:
    return frozenset(
        name
        for name, spec in specs().items()
        if spec.input_model.pages_by == "offset" and spec.output_model.counts_offset_rows
    )


def test_only_the_tools_that_were_walked_say_how_many_follow() -> None:
    assert says_it() == SAYS_IT
    for name in ("jellyfin_history", "emby_history", "tautulli_history", "docker_logs"):
        assert name not in says_it()


async def walked(
    run: Run, tool: str, count: int, extra: dict[str, Any], pattern: str = r"Zq(\d{4})"
) -> list[tuple[int, int | None, int]]:
    """Each page of a read by the hint alone: its first offset, what a cut to its first row says
    follows (None if it says nothing), and the rows that really follow that row."""
    model = specs()[tool].input_model
    pages: list[tuple[int, list[int], int | None]] = []
    offset = 0
    for _ in range(count + 3):
        arguments = {"limit": PAGE, "offset": offset, **extra}
        output = await run(count, dict(arguments))
        rows = keys_in(output, pattern)
        if not rows:
            break
        parsed = model.model_validate_json(json.dumps(arguments))
        following = _following(output, parsed, 1)
        pages.append((offset, rows, following[0] if following else None))
        offset += len(rows)
    every = sum(len(rows) for _, rows, _ in pages)
    before, found = 0, []
    for start, rows, said in pages:
        found.append((start, said, every - (before + 1)))
        before += len(rows)
    return found


async def check(
    run: Run, tool: str, count: int, extra: dict[str, Any], rows: int, pattern: str = r"Zq(\d{4})"
) -> None:
    found = await walked(run, tool, count, extra, pattern)
    assert found, tool
    assert sum(1 for _ in found) >= 2
    for start, said, really in found:
        assert said == really, f"{tool} {extra}: at {start} it says {said}, {really} follow"
    assert found[0][2] == rows - 1, f"{tool} {extra}: the walk read {found[0][2] + 1} rows"


@pytest.mark.parametrize("case", [c for c in CASES if c.tool in SAYS_IT], ids=lambda c: c.tool)
async def test_the_count_of_a_cut_is_what_follows_for_each_tool_that_says_it(case: Case) -> None:
    rows = len(expected(case, case.count))
    await check(case.run, case.tool, case.count, {}, rows, case.pattern)


def test_every_tool_that_says_it_has_a_walk() -> None:
    walked_here = {c.tool for c in CASES} | {name for name, *_ in FILTERED}
    assert walked_here >= SAYS_IT


# --- with a filter --------------------------------------------------------------------------


def sonarr_missing_run(count: int, arguments: dict[str, Any]) -> Awaitable[ToolOutput]:
    rows = [
        {**EPISODE, "id": n, "title": token(n), "seriesId": 7 if n % 2 == 0 else 8}
        for n in range(count)
    ]

    async def go() -> ToolOutput:
        output, _ = await call(
            SONARR, "sonarr_missing", {"/api/v3/wanted/missing": paged(rows)}, arguments
        )
        return output

    return go()


def lidarr_missing_run(count: int, arguments: dict[str, Any]) -> Awaitable[ToolOutput]:
    rows = [
        {**LIDARR_ALBUM, "id": n, "title": token(n), "artistId": 7 if n % 3 == 0 else 8}
        for n in range(count)
    ]

    async def go() -> ToolOutput:
        output, _ = await call(
            LIDARR, "lidarr_missing", {"/api/v1/wanted/missing": paged(rows)}, arguments
        )
        return output

    return go()


def sab_queue_run(count: int, arguments: dict[str, Any]) -> Awaitable[ToolOutput]:
    fake = FakeSab(
        queue=[slot(n, filename=token(n), cat="tv" if n % 2 else "movies") for n in range(count)]
    )

    async def go() -> ToolOutput:
        output, _ = await call(SABNZBD, "sabnzbd_queue", {"/api": fake}, arguments)
        return output

    return go()


def sab_history_run(count: int, arguments: dict[str, Any]) -> Awaitable[ToolOutput]:
    fake = FakeSab(
        history=[hist(n, name=token(n), category="tv" if n % 2 else "movies") for n in range(count)]
    )

    async def go() -> ToolOutput:
        output, _ = await call(SABNZBD, "sabnzbd_history", {"/api": fake}, arguments)
        return output

    return go()


def nzbget_history_run(count: int, arguments: dict[str, Any]) -> Awaitable[ToolOutput]:
    done = [
        nzbget_entry(
            n + 1, token(n), "SUCCESS/ALL" if n % 2 == 0 else "FAILURE/PAR", 1_766_000_000 - n * 60
        )
        for n in range(count)
    ]

    async def go() -> ToolOutput:
        output: ToolOutput = await nzbget_run(
            "nzbget_history", arguments, results={"history": done}
        )
        return output

    return go()


# tool, run, the filter, and how many of 20 rows it keeps.
FILTERED: list[tuple[str, Run, dict[str, Any], int]] = [
    ("sonarr_missing", sonarr_missing_run, {"series_id": 7}, 10),
    ("lidarr_missing", lidarr_missing_run, {"artist_id": 7}, 7),
    ("sabnzbd_queue", sab_queue_run, {"category": "tv"}, 10),
    ("sabnzbd_history", sab_history_run, {"category": "movies"}, 10),
    ("nzbget_history", nzbget_history_run, {"outcome": "FAILURE"}, 10),
]


@pytest.mark.parametrize("filtered", FILTERED, ids=lambda f: f"{f[0]} {f[2]}")
async def test_the_count_of_a_cut_is_right_with_a_filter(
    filtered: tuple[str, Run, dict[str, Any], int],
) -> None:
    tool, run, extra, rows = filtered
    await check(run, tool, 20, extra, rows)
