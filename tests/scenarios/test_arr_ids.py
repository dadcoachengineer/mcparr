"""The ids an arr gives are the ids it asks for, and one id leads to one title's rows only (#546).

``sonarr_item`` gives a series id and the id of each episode, the queue and the history give them
back as ``series_id`` and ``episode_id``, and each queue and history takes them as arguments. The
survey sees the same number in these fields, so each is tried here as an assistant would: the id
from one answer into the next call, which must hold that title's rows and not another's. A queue
narrowed to one title also says how many downloads the app cannot match to a title.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from scenarios.harness import Stack
from scenarios.world import (
    HARD,
    HD,
    LANTERN,
    TV,
    build_world,
    download_failed,
    show_stuck_and_one_unmatched,
    two_films_queued,
)

pytestmark = pytest.mark.anyio


async def _ids(stack: Stack) -> tuple[int, int]:
    """Paper Lanterns' series id, and the id of its episode 5, from sonarr_item."""
    item = await stack.call(
        "sonarr_item", instance=TV, title="Paper Lanterns", episodes=True, season=2
    )
    episodes = {e["number"]: e["id"] for e in item.data["season_episodes"]["items"]}
    return item.data["items"][0]["id"], episodes[5]


async def test_the_series_id_of_the_item_narrows_the_queue_and_the_history(tmp_path: Path) -> None:
    stack = Stack.build(tmp_path, download_failed(show_stuck_and_one_unmatched(build_world())))
    async with stack.session():
        series, _ = await _ids(stack)
        queue = await stack.call("sonarr_queue", instance=TV, series_id=series)
        history = await stack.call("sonarr_history", instance=TV, series_id=series)
        other = await stack.call("sonarr_queue", instance=TV, series_id=series + 1)
    assert {row["series_id"] for row in queue.data["items"]} == {series}
    assert {row["series_id"] for row in history.data["items"]} == {series}
    assert other.data["items"] == [], "another series id must hold none of this series' rows"


async def test_the_episode_id_of_the_item_narrows_the_queue_to_that_episode(tmp_path: Path) -> None:
    stack = Stack.build(tmp_path, show_stuck_and_one_unmatched(build_world()))
    async with stack.session():
        series, episode = await _ids(stack)
        queue = await stack.call("sonarr_queue", instance=TV, series_id=series, episode_id=episode)
        elsewhere = await stack.call(
            "sonarr_queue", instance=TV, series_id=series, episode_id=episode + 1
        )
    assert [row["episode_id"] for row in queue.data["items"]] == [episode]
    assert elsewhere.data["items"] == []


async def test_a_queue_for_one_title_counts_what_the_app_cannot_match(tmp_path: Path) -> None:
    stack = Stack.build(tmp_path, show_stuck_and_one_unmatched(build_world()))
    async with stack.session():
        series, _ = await _ids(stack)
        narrowed = await stack.call("sonarr_queue", instance=TV, series_id=series)
        whole = await stack.call("sonarr_queue", instance=TV)
    assert narrowed.data["unmatched"]["count"] == 1
    assert not any(row["unknown"] for row in narrowed.data["items"])
    assert [row["unknown"] for row in whole.data["items"]].count(True) == 1
    assert whole.data.get("unmatched") is None, "the whole queue lists them: nothing is left out"


async def test_the_movie_id_narrows_radarrs_queue_and_history_to_that_film(tmp_path: Path) -> None:
    world = download_failed(two_films_queued(build_world()))
    stack = Stack.build(tmp_path, world)
    async with stack.session():
        ids = []
        for key in (LANTERN, HARD):
            reply = await stack.call("radarr_item", instance=HD, title=world.title(key).name)
            assert reply.data["items"], f"Radarr does not hold {key}"
            ids.append(reply.data["items"][0]["id"])
        for movie in ids:
            queue = await stack.call("radarr_queue", instance=HD, movie_id=movie)
            history = await stack.call("radarr_history", instance=HD, movie_id=movie)
            assert queue.data["items"], "the film is queued and its queue is empty"
            assert {row["movie_id"] for row in queue.data["items"]} == {movie}
            assert {row["movie_id"] for row in history.data["items"]} == {movie}
