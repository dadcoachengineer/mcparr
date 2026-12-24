"""Nobody is called unwatched on the strength of what MCParr does not know (#520).

People delete files on this. Three things are measured: a mark a user set on Jellyfin or Emby is
never read as "not played", an item a user could not be read for is "not known" and never
"not played", and every tool whose list could be mistaken for a list of what nobody played says
in its description what it does not know.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from mcparr.kinds.common import (
    NO_PLAY_DATA,
    NO_PLAYS_CLAUSE,
    NOT_SHOWN_AS_PLAYED,
    SCHEDULED_NOT_UNWATCHED,
)
from scenarios.apps_media import library_key
from scenarios.harness import Stack
from scenarios.world import (
    GLASS,
    HARD,
    LANTERN,
    UNSEEN,
    World,
    build_world,
    marked_played_by_hand,
)

pytestmark = pytest.mark.anyio
SERVERS = ("jellyfin", "emby")


def has_mark(world: World, server: str, title: str) -> bool:
    return any(m.server == server and m.title == title and m.copy == 0 for m in world.marks) or any(
        p.server == server and p.title == title and p.percent >= 90 and p.episode is None
        for p in world.plays
    )


@pytest.mark.parametrize("server", SERVERS)
async def test_a_mark_a_user_set_is_never_read_as_not_played(server: str, tmp_path: Path) -> None:
    """Over every film of the world, with and without marks: where the world has a mark or a play
    on this server, the answer is true or not known, never false."""
    for number, world in enumerate((build_world(), marked_played_by_hand(build_world()))):
        folder = tmp_path / str(number)
        folder.mkdir()
        stack = Stack.build(folder, world)
        async with stack.session():
            for title in (LANTERN, GLASS, HARD, UNSEEN):
                reply = await stack.call(
                    f"{server}_item", item_id=library_key(world, server, title)
                )
                if reply.error:
                    continue  # the server does not hold this title
                said = reply.data["played_by_anyone"]
                if has_mark(world, server, title):
                    assert said is not False, f"{server} {title}: a mark came out as not played"
                assert said is not False or reply.data["users_read"] == reply.data["users_total"], (
                    f"{server} {title}: not played, though not every user was read"
                )


async def test_a_user_who_could_not_be_read_makes_the_answer_not_known(tmp_path: Path) -> None:
    world = marked_played_by_hand(build_world())
    stack = Stack.build(tmp_path, world)
    async with stack.session():
        glass = await stack.call("jellyfin_item", item_id=library_key(world, "jellyfin", GLASS))
        orchard = await stack.call("jellyfin_item", item_id=library_key(world, "jellyfin", UNSEEN))
    assert glass.data["played_by_anyone"] is None, "no mark among 3 of 4 users is not known"
    assert (glass.data["users_read"], glass.data["users_total"]) == (3, 4)
    assert "does not mean it was not played" in glass.data["played_note"]
    assert orchard.data["played_by_anyone"] is True, "one mark is enough to say it was played"


async def test_a_second_copy_has_a_mark_of_its_own(tmp_path: Path) -> None:
    world = marked_played_by_hand(build_world())
    stack = Stack.build(tmp_path, world)
    first = library_key(world, "emby", UNSEEN)
    second = "7086"
    async with stack.session():
        one = await stack.call("emby_item", item_id=first)
        other = await stack.call("emby_item", item_id=second)
    assert one.data["played_by_anyone"] is True
    assert other.data["played_by_anyone"] is False, "nobody marked the second copy"
    assert "another folder is another item" in other.data["played_note"]


# What each tool of a media or arr app says about plays. A tool that is in neither table fails.
SAYS = {
    "emby_history": NOT_SHOWN_AS_PLAYED,
    "jellyfin_history": NOT_SHOWN_AS_PLAYED,
    "tautulli_history": NOT_SHOWN_AS_PLAYED,
    "tracearr_history": NOT_SHOWN_AS_PLAYED,
    "tracearr_watched": NOT_SHOWN_AS_PLAYED,
    "emby_recent": NO_PLAY_DATA,
    "jellyfin_recent": NO_PLAY_DATA,
    "plex_recent": NO_PLAY_DATA,
    "plex_item": NO_PLAY_DATA,
    "stack_find": NO_PLAY_DATA,
    "radarr_item": NO_PLAYS_CLAUSE,
    "sonarr_item": NO_PLAYS_CLAUSE,
}
NEEDS_NO_SENTENCE = {
    "emby_item": "its answer says played_by_anyone, how many users were read, and a note",
    "jellyfin_item": "its answer says played_by_anyone, how many users were read, and a note",
    "emby_sessions": "live sessions, not a list of titles to judge",
    "jellyfin_sessions": "live sessions, not a list of titles to judge",
    "plex_sessions": "live sessions, not a list of titles to judge",
    "tautulli_activity": "live sessions, not a list of titles to judge",
    "tracearr_streams": "live sessions, not a list of titles to judge",
    "emby_libraries": "library names and counts, no titles",
    "jellyfin_libraries": "library names and counts, no titles",
    "plex_libraries": "library names and counts, no titles",
    "tautulli_libraries": "library names and counts, no titles",
    "emby_tasks": "scheduled tasks of the server, no titles",
    "jellyfin_tasks": "scheduled tasks of the server, no titles",
    "emby_collections": "names of collections, no claim about plays",
    "jellyfin_collections": "names of collections, no claim about plays",
    "plex_collections": "names of collections, no claim about plays",
    "emby_collection": "the members of one collection, no claim about plays",
    "jellyfin_collection": "the members of one collection, no claim about plays",
    "plex_collection": "the members of one collection, no claim about plays",
    "tracearr_status": "the health of Tracearr, no titles",
    "tracearr_violations": "rule violations of users, not plays of titles",
}
MEDIA_KINDS = ("emby", "jellyfin", "plex", "tautulli", "tracearr", "maintainerr")
SENTENCES = (NO_PLAY_DATA, NOT_SHOWN_AS_PLAYED, SCHEDULED_NOT_UNWATCHED, NO_PLAYS_CLAUSE)


async def test_each_tool_that_lists_titles_says_what_it_does_not_know(tmp_path: Path) -> None:
    stack = Stack.build(tmp_path, build_world())
    specs = {s.name: s for s in stack.service.offered()}
    wanted = {n for n in specs if n.split("_")[0] in MEDIA_KINDS or n in SAYS or n == "stack_find"}
    left = sorted(wanted - set(SAYS) - set(NEEDS_NO_SENTENCE))
    assert not left, f"say what these tools do not know, or why they need not: {left}"
    for name, sentence in SAYS.items():
        assert sentence in specs[name].description, f"{name}: its description lacks the sentence"
    for name in NEEDS_NO_SENTENCE:
        assert name in specs, f"{name} is not a tool"
        assert not any(s in specs[name].description for s in SENTENCES), (
            f"{name} has a sentence: move it to SAYS"
        )


async def test_the_emby_users_are_read_with_the_query_and_one_read_each(tmp_path: Path) -> None:
    world = build_world()
    stack = Stack.build(tmp_path, world)
    async with stack.session():
        reply = await stack.call("emby_item", item_id=library_key(world, "emby", LANTERN))
    paths = [r.url.path for r in stack.sent if r.url.host == "192.0.2.17"] or [
        r.url.path for r in stack.sent
    ]
    assert "/emby/Users/Query" in paths, "MCParr did not list Emby's users with /Users/Query"
    assert sum(p.endswith("/Items") and "/Users/" in p for p in paths) == len(world.people), (
        "one read of the item for each user"
    )
    assert reply.data["users_total"] == len(world.people)
