"""qBittorrent's seeding goals and the space torrents hold (#453).

Everything is read from the one ``torrents/info`` answer the torrent list already reads: no request
is added, and none of them changes, stops or removes a torrent. The limits are the ones that apply
to a torrent (``max_ratio``, ``max_seeding_time`` and ``max_inactive_seeding_time``, in minutes,
-1 for none), read from qBittorrent's source in docs/services.md.
"""

from __future__ import annotations

import json
import math
import time
from email.utils import formatdate
from typing import Any

import httpx
import pytest
from kind_harness import call as plain_call
from kind_harness import dumped, tool

from mcparr.kinds import qbittorrent as qb
from mcparr.kinds import torrents as tq
from mcparr.kinds.qbittorrent import QBITTORRENT, REQUESTS
from mcparr.outbound.client import DEFAULT_MAX_RESPONSE_BYTES
from mcparr.tools.registry import ToolOutput

pytestmark = pytest.mark.anyio

NOW = 1_800_000_000
INFO = "/api/v2/torrents/info"
CATEGORIES = "/api/v2/torrents/categories"
COUNT = "/api/v2/torrents/count"
GIB = 1024**3
CAUTION_START = "Sizes are an upper bound"


SKEW = 120  # seconds: the most the Date may differ, and what is taken off the inactive time


@pytest.fixture(autouse=True)
def _local_clock(monkeypatch: pytest.MonkeyPatch) -> None:
    """This machine's clock, for the check of qBittorrent's Date against it."""
    monkeypatch.setattr(qb, "_now", lambda: float(NOW))


def http_date(moment: float) -> str:
    return formatdate(moment, usegmt=True)


def dated(listed: object, date: str | None = None) -> Any:
    """An answer of ``torrents/info`` that carries qBittorrent's own ``Date``, as it does."""
    headers = {"date": http_date(NOW) if date is None else date}

    def answer(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=listed, headers=headers)

    return answer


async def call(
    kind: Any, name: str, answers: dict[str, Any], *rest: Any, **kw: Any
) -> tuple[ToolOutput, Any]:
    """The harness's call, with a ``Date`` on the torrent list unless the test gives its own."""
    given = dict(answers)
    if INFO in given and not callable(given[INFO]):
        given[INFO] = dated(given[INFO])
    return await plain_call(kind, name, given, *rest, **kw)


def seed(name: str = "Show.S01", **extra: Any) -> dict[str, Any]:
    """A finished torrent with no limit at all, a ratio of 1 and a day of seeding."""
    base: dict[str, Any] = {
        "name": name,
        "category": "tv",
        "state": "stalledUP",
        "progress": 1,
        "ratio": 1.0,
        "size": GIB,
        "completed": GIB,
        "total_size": GIB,
        "seeding_time": 86400,
        "added_on": NOW - 200000,
        "last_activity": NOW - 60,
        "content_path": f"/data/{name}",
        "max_ratio": -1,
        "max_seeding_time": -1,
        "max_inactive_seeding_time": -1,
        "ratio_limit": -2,
        "seeding_time_limit": -2,
        "inactive_seeding_time_limit": -2,
    }
    base.update(extra)
    return base


async def goal(**extra: Any) -> dict[str, Any]:
    output, _ = await call(
        QBITTORRENT, "qbittorrent_torrents", {INFO: [seed(**extra)], "/api/v2/torrents/count": b"1"}
    )
    [item] = output.model_dump()["items"]
    result: dict[str, Any] = item["goal"]
    return filled(result)


def filled(goal: dict[str, Any]) -> dict[str, Any]:
    """A goal as the answer gives it, with each field the answer leaves out when it is null put
    back as None, so that a test reads a value or its absence in one way (see
    ``test_a_goal_leaves_out_what_is_null_and_nothing_else``)."""
    full = {"progress": None, "nearest": None, "why": None, **goal}
    for name in ("ratio", "seeding_time", "inactive_time"):
        full[name] = {"value": None, "share": None, "reached": None, "why": None, **goal[name]}
    return full


# --- the table: limits against states ---------------------------------------------------------

# Each row: the fields of a finished torrent that is not forced, and its status.
LIMITS: dict[str, tuple[dict[str, Any], str]] = {
    "no limit": ({}, "none"),
    "ratio, short": ({"max_ratio": 2.0, "ratio": 1.99}, "not_reached"),
    "ratio, met": ({"max_ratio": 2.0, "ratio": 2.0}, "reached"),
    "time, short": ({"max_seeding_time": 60, "seeding_time": 3599}, "not_reached"),
    "time, met": ({"max_seeding_time": 60, "seeding_time": 3600}, "reached"),
    "both, ratio met": (
        {"max_ratio": 2.0, "ratio": 2.5, "max_seeding_time": 6000, "seeding_time": 100},
        "reached",
    ),
    "both, time met": (
        {"max_ratio": 2.0, "ratio": 0.5, "max_seeding_time": 60, "seeding_time": 7200},
        "reached",
    ),
    "both, neither": (
        {"max_ratio": 2.0, "ratio": 0.5, "max_seeding_time": 6000, "seeding_time": 100},
        "not_reached",
    ),
    "inactive, short": (
        {"max_inactive_seeding_time": 10, "last_activity": NOW - 599 - SKEW},
        "not_reached",
    ),
    "inactive, met": (
        {"max_inactive_seeding_time": 10, "last_activity": NOW - 600 - SKEW},
        "reached",
    ),
    "ratio 0": ({"max_ratio": 0, "ratio": 0.0}, "reached"),
    "seeding time 0": ({"max_seeding_time": 0, "seeding_time": 0}, "reached"),
    "inactive 0": ({"max_inactive_seeding_time": 0, "last_activity": NOW}, "reached"),
}
SEEDING = ["uploading", "stalledUP", "queuedUP", "pausedUP", "stoppedUP"]
DOWNLOADING = [
    "downloading",
    "metaDL",
    "forcedMetaDL",
    "stalledDL",
    "queuedDL",
    "pausedDL",
    "stoppedDL",
    "forcedDL",
]
UNCHECKED = ["checkingUP", "checkingDL", "checkingResumeData", "moving", "error", "missingFiles"]


@pytest.mark.parametrize("limit", LIMITS)
@pytest.mark.parametrize("state", SEEDING)
async def test_a_finished_torrent_is_judged_by_its_limits(state: str, limit: str) -> None:
    fields, status = LIMITS[limit]
    assert (await goal(state=state, **fields))["status"] == status


@pytest.mark.parametrize("limit", LIMITS)
async def test_a_forced_torrent_ignores_every_limit(limit: str) -> None:
    result = await goal(state="forcedUP", **LIMITS[limit][0])
    assert result["status"] == "forced"
    assert result["progress"] is None


@pytest.mark.parametrize("limit", LIMITS)
@pytest.mark.parametrize("state", DOWNLOADING)
async def test_a_torrent_that_is_not_finished_has_no_goal_yet(state: str, limit: str) -> None:
    assert (await goal(state=state, **LIMITS[limit][0]))["status"] == "downloading"


@pytest.mark.parametrize("state", [*UNCHECKED, "unknown", "somethingNew", None, 7])
async def test_a_torrent_whose_state_does_not_say_is_not_judged(state: object) -> None:
    result = await goal(state=state, max_ratio=0.0)
    assert result["status"] == "not_checked"
    assert result["progress"] is None


# --- what the numbers say ---------------------------------------------------------------------


async def test_a_limit_in_minutes_is_given_in_seconds_with_the_share_reached() -> None:
    result = await goal(max_seeding_time=2880, seeding_time=86400, ratio=0.5, max_ratio=2.0)
    assert result["seeding_time"] == {
        "state": "set",
        "value": 172800,
        "share": 0.5,
        "reached": False,
        "why": None,
    }
    assert result["ratio"] == {
        "state": "set",
        "value": 2.0,
        "share": 0.25,
        "reached": False,
        "why": None,
    }
    assert result["progress"] == 0.5
    assert result["nearest"] == "seeding_time"
    assert result["mode"] == "any"


async def test_the_nearest_limit_is_the_one_with_the_most_reached() -> None:
    result = await goal(
        max_ratio=2.0,
        ratio=1.8,
        max_seeding_time=1000,
        seeding_time=3000,
        max_inactive_seeding_time=100,
        last_activity=NOW - 60,
    )
    assert (result["status"], result["nearest"]) == ("not_reached", "ratio")
    assert result["progress"] == pytest.approx(0.9)


async def test_a_met_goal_names_the_first_limit_that_is_met_in_qbittorrent_s_order() -> None:
    result = await goal(
        max_ratio=1.0,
        ratio=1.5,
        max_seeding_time=1,
        seeding_time=999,
        max_inactive_seeding_time=1,
        last_activity=NOW - 999,
    )
    assert (result["status"], result["nearest"], result["progress"]) == ("reached", "ratio", 1.0)


async def test_a_limit_that_is_none_is_told_from_one_that_is_not_known() -> None:
    none = await goal(max_ratio=-1)
    assert none["ratio"] == {
        "state": "none",
        "value": None,
        "share": None,
        "reached": None,
        "why": None,
    }
    missing = {k: v for k, v in seed().items() if k != "max_ratio"}
    output, _ = await call(
        QBITTORRENT, "qbittorrent_torrents", {INFO: [missing], "/api/v2/torrents/count": b"1"}
    )
    unknown = filled(output.model_dump()["items"][0]["goal"])
    assert unknown["ratio"] == {
        "state": "unknown",
        "value": None,
        "share": None,
        "reached": None,
        "why": None,
    }
    # Nothing is guessed from a limit that is not known: the other two being none is not enough.
    assert unknown["status"] == "not_checked"
    assert none["status"] == "none"


@pytest.mark.parametrize("bad", [None, "2", True, -2, -0.5, [], {}])
async def test_a_limit_of_another_shape_is_unknown_never_a_limit(bad: object) -> None:
    result = await goal(max_ratio=bad, max_seeding_time=bad, max_inactive_seeding_time=bad)
    for name in ("ratio", "seeding_time", "inactive_time"):
        assert result[name]["state"] == "unknown"
    assert result["status"] == "not_checked"


async def test_a_time_limit_that_is_not_whole_minutes_is_unknown() -> None:
    assert (await goal(max_seeding_time=1.5))["seeding_time"]["state"] == "unknown"


async def test_an_unknown_limit_does_not_hide_a_limit_that_is_met() -> None:
    result = await goal(max_ratio=1.0, ratio=2.0, max_seeding_time="x")
    assert result["status"] == "reached"


async def test_an_unknown_limit_stops_a_not_reached_from_being_claimed() -> None:
    result = await goal(max_ratio=5.0, ratio=1.0, max_seeding_time=None)
    assert result["status"] == "not_checked"


async def test_a_limit_without_what_it_is_measured_against_is_not_judged() -> None:
    no_ratio = await goal(max_ratio=1.0, ratio="x")
    assert no_ratio["status"] == "not_checked"
    assert no_ratio["ratio"]["share"] is None
    assert (await goal(max_seeding_time=1, seeding_time=None))["status"] == "not_checked"
    assert (await goal(max_inactive_seeding_time=1, last_activity=0))["status"] == "not_checked"


async def test_a_ratio_of_minus_one_is_never_taken_to_be_infinite() -> None:
    # 5.x writes a ratio past what it can say as -1, but nothing here tells it from another case,
    # and "reached" is said only where qBittorrent would act.
    result = await goal(max_ratio=9999.0, ratio=-1)
    assert result["status"] == "not_checked"
    assert result["ratio"]["why"] == "ratio_unknown"


async def test_a_ratio_below_minus_one_is_not_a_ratio() -> None:
    assert (await goal(max_ratio=1.0, ratio=-5))["status"] == "not_checked"


async def test_inactive_time_runs_from_the_last_activity_by_the_tool_s_clock() -> None:
    # The 2 minutes the two clocks may differ are taken off, so a skew never makes it early.
    result = await goal(max_inactive_seeding_time=10, last_activity=NOW - SKEW - 300)
    assert result["inactive_time"]["share"] == 0.5
    within = await goal(max_inactive_seeding_time=10, last_activity=NOW - 30)
    assert within["inactive_time"]["share"] == 0.0


# --- the mode and the action (5.x says them; 4.6 does not) ------------------------------------


async def test_match_all_needs_every_limit_and_its_progress_is_the_smallest() -> None:
    fields = {
        "share_limits_mode": "MatchAll",
        "max_ratio": 2.0,
        "ratio": 3.0,
        "max_seeding_time": 100,
        "seeding_time": 3000,
    }
    short = await goal(**fields)
    assert (short["status"], short["mode"]) == ("not_reached", "all")
    assert short["progress"] == 0.5
    met = await goal(**{**fields, "seeding_time": 6000})
    assert (met["status"], met["progress"]) == ("reached", 1.0)


async def test_match_all_with_a_limit_not_known_waits_unless_one_is_short() -> None:
    base = {"share_limits_mode": "MatchAll", "max_ratio": 2.0, "max_seeding_time": None}
    assert (await goal(**base, ratio=3.0))["status"] == "not_checked"
    assert (await goal(**base, ratio=1.0))["status"] == "not_reached"


UNKNOWN_MODES = ["Default", "", "matchall", 1, None, [], {}]


@pytest.mark.parametrize("mode", UNKNOWN_MODES)
async def test_a_mode_that_is_not_known_still_answers_where_it_does_not_matter(
    mode: object,
) -> None:
    both: dict[str, Any] = {
        "share_limits_mode": mode,
        "max_ratio": 2.0,
        "max_seeding_time": 100,
    }
    one = await goal(share_limits_mode=mode, max_ratio=0.0)
    assert (one["status"], one["mode"]) == ("reached", None)  # one limit: any and all agree
    met = await goal(**both, ratio=3.0, seeding_time=6000)
    assert (met["status"], met["progress"]) == ("reached", 1.0)  # every limit met
    short = await goal(**both, ratio=1.0, seeding_time=3000)
    assert (short["status"], short["mode"]) == ("not_reached", None)  # none met
    between = await goal(**both, ratio=3.0, seeding_time=3000)
    assert (between["status"], between["why"], between["progress"]) == (
        "not_checked",
        "mode",
        None,
    )
    assert (await goal(share_limits_mode=mode))["status"] == "none"


async def test_a_library_of_default_modes_is_mostly_answered() -> None:
    # 5.x gives a torrent's own mode, usually "Default": only a torrent that one limit has met and
    # another has not depends on it.
    library = [
        seed(f"t{i}", share_limits_mode="Default", share_limit_action="Default", **fields)
        for i, fields in enumerate(
            [{"max_ratio": 2.0, "ratio": 3.0}] * 40
            + [{"max_ratio": 2.0, "ratio": 1.0, "max_seeding_time": 100, "seeding_time": 60}] * 30
            + [{}] * 20
            + [{"max_ratio": 2.0, "ratio": 3.0, "max_seeding_time": 100, "seeding_time": 60}] * 10
        )
    ]
    overall = (await usage(library))["overall"]
    assert overall["total"]["torrents"] == 100
    assert overall["not_checked"]["torrents"] == 10
    assert overall["goal_reached"]["torrents"] == 40
    assert overall["goal_not_reached"]["torrents"] == 30
    assert overall["no_goal"]["torrents"] == 20
    assert overall["goal_reached_by_action"]["unknown"]["torrents"] == 40


@pytest.mark.parametrize("state", [[], {}, ["stalledUP"], {"a": 1}, 1.5, True])
async def test_a_state_that_is_not_text_is_one_odd_row_not_a_failed_answer(state: object) -> None:
    result = await goal(state=state)
    assert (result["status"], result["why"]) == ("not_checked", "state")
    answer = await usage([seed("a"), seed("b", state=state)])
    assert answer["overall"]["total"]["torrents"] == 2


async def test_without_a_mode_field_the_first_limit_met_is_the_goal() -> None:
    result = await goal(max_ratio=0.0)
    assert (result["status"], result["mode"]) == ("reached", "any")


@pytest.mark.parametrize(
    ("given", "shown"),
    [
        ("Stop", "stop"),
        ("Remove", "remove"),
        ("RemoveWithContent", "remove_with_content"),
        ("EnableSuperSeeding", "super_seeding"),
        ("Default", None),
        ("Delete", None),
        (3, None),
    ],
)
async def test_the_action_is_one_of_four_words_or_null(given: object, shown: str | None) -> None:
    assert (await goal(share_limit_action=given))["action"] == shown


async def test_no_action_field_is_a_null_action() -> None:
    assert (await goal())["action"] is None


# --- qbit_manage and the torrent's own limit --------------------------------------------------


async def test_a_torrent_held_at_no_limit_by_a_tool_has_no_goal_whatever_it_has_seeded() -> None:
    # qbit_manage sets a torrent's limits to "none" until its own rules are met: qBittorrent has
    # no goal for it, so it is counted as that, however high the ratio and long the time.
    result = await goal(ratio=40.0, seeding_time=10_000_000, last_activity=NOW - 10_000_000)
    assert result["status"] == "none"
    categories, _ = await call(
        QBITTORRENT,
        "qbittorrent_categories",
        {CATEGORIES: {}, INFO: [seed(ratio=40.0, seeding_time=10_000_000)]},
    )
    assert categories.model_dump()["overall"]["no_goal"]["torrents"] == 1


async def test_the_resolved_limit_is_used_not_the_torrent_s_own_setting() -> None:
    # ratio_limit -2 is "use the global"; max_ratio is what that came to.
    result = await goal(ratio_limit=-2, max_ratio=1.5, ratio=2.0)
    assert result["status"] == "reached"
    assert (await goal(ratio_limit=0.5, max_ratio=-1, ratio=2.0))["status"] == "none"


# --- the torrent list -------------------------------------------------------------------------


async def test_a_torrent_shows_its_goal_in_the_text_with_units_a_reader_knows() -> None:
    output, _ = await call(
        QBITTORRENT,
        "qbittorrent_torrents",
        {
            INFO: [seed(max_ratio=2.0, ratio=1.0, max_seeding_time=2880, seeding_time=86400)],
            "/api/v2/torrents/count": b"1",
        },
    )
    text = output.text()
    assert "goal not reached 50%, nearest ratio" in text or "goal not reached 50%" in text
    assert "ratio 2 (50%)" in text
    assert "seeding time 2d 0h (50%)" in text
    assert "inactive time no limit" in text


async def test_a_torrent_with_no_limit_at_all_says_no_limits_once() -> None:
    output, _ = await call(
        QBITTORRENT, "qbittorrent_torrents", {INFO: [seed()], "/api/v2/torrents/count": b"1"}
    )
    text = output.text()
    assert "; no limits" in text
    assert "no limit," not in text
    assert "ratio no limit" not in text


async def test_one_limit_that_is_set_or_unknown_keeps_every_limit_in_the_text() -> None:
    one = seed(max_ratio=2.0, ratio=1.0)
    output, _ = await call(
        QBITTORRENT, "qbittorrent_torrents", {INFO: [one], "/api/v2/torrents/count": b"1"}
    )
    assert "no limits" not in output.text()
    assert "seeding time no limit, inactive time no limit" in output.text()


async def test_the_text_of_a_torrent_past_its_goal_says_it_may_only_stop() -> None:
    past, _ = await call(
        QBITTORRENT,
        "qbittorrent_torrents",
        {INFO: [seed(max_ratio=1.0, ratio=2.0)], COUNT: b"1"},
    )
    assert "goal reached (may only stop it)" in past.text()
    short, _ = await call(
        QBITTORRENT,
        "qbittorrent_torrents",
        {INFO: [seed(max_ratio=5.0, ratio=2.0)], COUNT: b"1"},
    )
    assert "may only stop" not in short.text()


async def test_only_the_torrents_past_their_goal_are_shown_on_request() -> None:
    listed = [
        seed("A", max_ratio=1.0, ratio=2.0),
        seed("B", max_ratio=5.0, ratio=2.0),
        seed("C", max_ratio=1.0, ratio=3.0, state="forcedUP"),
        seed("D", max_ratio=1.0, ratio=9.0),
        seed("E", max_ratio=1.0, ratio=9.0),
    ]
    output, context = await call(
        QBITTORRENT, "qbittorrent_torrents", {INFO: listed}, {"past_goal": True, "limit": 2}
    )
    assert isinstance(output, qb.Torrents)
    names = [t.name for t in output.items]
    assert [n.split(">>")[1].split("<<")[0] for n in names if n] == ["A", "D"]
    assert output.returned == 2
    assert output.truncated is True
    assert output.total is None
    # Every torrent is read to pick them, so no limit is sent, and there is no count request.
    [request] = [r for r in context.sent if r.url.path == INFO]
    assert "limit" not in dict(request.url.params)
    assert not [r for r in context.sent if r.url.path.endswith("/count")]


async def test_past_goal_alone_is_not_truncated_when_all_fit() -> None:
    output, _ = await call(
        QBITTORRENT,
        "qbittorrent_torrents",
        {INFO: [seed("A", max_ratio=1.0, ratio=2.0), seed("B")]},
        {"past_goal": True},
    )
    assert isinstance(output, qb.Torrents)
    assert (output.returned, output.truncated) == (1, False)


async def test_past_goal_keeps_the_other_filters() -> None:
    _, context = await call(
        QBITTORRENT,
        "qbittorrent_torrents",
        {INFO: []},
        {"past_goal": True, "filter": "seeding", "category": "tv"},
    )
    [request] = [r for r in context.sent if r.url.path == INFO]
    assert dict(request.url.params) == {
        "sort": "added_on",
        "reverse": "true",
        "filter": "seeding",
        "category": "tv",
    }


async def test_without_past_goal_the_request_is_what_it_was() -> None:
    _, context = await call(
        QBITTORRENT, "qbittorrent_torrents", {INFO: [], "/api/v2/torrents/count": b"0"}
    )
    [request] = [r for r in context.sent if r.url.path == INFO]
    assert dict(request.url.params) == {
        "sort": "added_on",
        "reverse": "true",
        "filter": "all",
        "limit": "51",
    }


async def test_a_goal_adds_no_free_text_or_path() -> None:
    output, _ = await call(
        QBITTORRENT,
        "qbittorrent_torrents",
        {INFO: [seed(share_limit_action="Remove")], "/api/v2/torrents/count": b"1"},
    )
    dump = filled(output.model_dump(mode="json")["items"][0]["goal"])
    assert "/data" not in json.dumps(dump)
    assert set(dump) == {
        "status",
        "progress",
        "nearest",
        "mode",
        "action",
        "ratio",
        "seeding_time",
        "inactive_time",
        "why",
    }


async def test_a_goal_leaves_out_what_is_null_and_nothing_else() -> None:
    """A null ``progress``, ``nearest`` or ``why``, and a limit's null ``value``, ``share``,
    ``reached`` and ``why``, are not in the answer (it is shorter and no fact goes: ``state`` says
    what a missing value means); ``mode`` and ``action``, null where not known, stay."""
    none = (
        await call(
            QBITTORRENT,
            "qbittorrent_torrents",
            {INFO: [seed()], "/api/v2/torrents/count": b"1"},
        )
    )[0].model_dump(mode="json")["items"][0]["goal"]
    assert none == {
        "status": "none",
        "mode": "any",
        "action": None,
        "ratio": {"state": "none"},
        "seeding_time": {"state": "none"},
        "inactive_time": {"state": "none"},
    }
    short = await goal(max_ratio=2.0, ratio=1.0)
    assert short["ratio"] == {
        "state": "set",
        "value": 2.0,
        "share": 0.5,
        "reached": False,
        "why": None,
    }
    assert short["progress"] == 0.5
    output, _ = await call(
        QBITTORRENT, "qbittorrent_torrents", {INFO: [seed(max_ratio=2.0, ratio=1.0)], COUNT: b"1"}
    )
    assert "why" not in output.model_dump(mode="json")["items"][0]["goal"]["ratio"]
    text = output.text()
    assert "no limits" not in text  # a goal with a limit says it, not this


# --- the categories ---------------------------------------------------------------------------

CATS = {"tv": {"name": "tv"}, "movies": {"name": "movies"}, "tv/4k": {"name": "tv/4k"}}


async def usage(listed: list[Any], cats: Any = None) -> dict[str, Any]:
    output, _ = await call(
        QBITTORRENT,
        "qbittorrent_categories",
        {CATEGORIES: CATS if cats is None else cats, INFO: listed},
    )
    result: dict[str, Any] = output.model_dump()
    return result


def tally(torrents: int, size: int, completed: int, unsized: int = 0) -> dict[str, int]:
    return {"torrents": torrents, "size": size, "completed": completed, "unsized": unsized}


def entry(result: dict[str, Any], name: str | None) -> dict[str, Any]:
    wanted = None if name is None else f"<<untrusted:qbittorrent.category.name>>{name}<</>>"
    [found] = [
        e
        for e in result["by_category"]
        if e["name"] == wanted and e["uncategorized"] is (name is None)
    ]
    found_: dict[str, Any] = found
    return found_


async def test_each_category_and_all_together_are_split_by_goal() -> None:
    listed = [
        seed("a", size=3 * GIB, completed=3 * GIB, max_ratio=1.0, ratio=2.0),
        seed("b", size=2 * GIB, completed=2 * GIB, max_ratio=5.0, ratio=2.0),
        seed("c", size=GIB, completed=GIB),
        seed("d", size=4 * GIB, completed=GIB, state="downloading", progress=0.25),
        seed("e", size=GIB, completed=GIB, state="checkingUP"),
        seed("f", size=5 * GIB, completed=5 * GIB, category="movies", max_ratio=1.0, ratio=1.0),
    ]
    result = await usage(listed)
    tv = entry(result, "tv")
    assert tv["total"] == tally(5, 11 * GIB, 8 * GIB)
    assert tv["goal_reached"] == tally(1, 3 * GIB, 3 * GIB)
    assert tv["goal_not_reached"] == tally(1, 2 * GIB, 2 * GIB)
    assert tv["no_goal"] == tally(1, GIB, GIB)
    assert tv["downloading"] == tally(1, 4 * GIB, GIB)
    assert tv["not_checked"] == tally(1, GIB, GIB)
    movies = entry(result, "movies")
    assert movies["goal_reached"]["torrents"] == 1
    overall = result["overall"]
    assert overall["name"] is None
    assert overall["uncategorized"] is False
    assert overall["total"]["torrents"] == 6
    assert overall["total"]["size"] == 16 * GIB
    for part in ("goal_reached", "goal_not_reached", "no_goal", "downloading", "not_checked"):
        assert overall[part]["torrents"] == tv[part]["torrents"] + movies[part]["torrents"]


async def test_the_parts_always_add_up_to_the_total() -> None:
    listed = [
        seed(f"t{i}", state=s)
        for i, s in enumerate(SEEDING + DOWNLOADING + UNCHECKED + ["forcedUP"])
    ]
    overall = (await usage(listed))["overall"]
    parts = ("goal_reached", "goal_not_reached", "no_goal", "downloading", "not_checked")
    for key in ("torrents", "size", "completed"):
        assert sum(overall[p][key] for p in parts) == overall["total"][key]
    assert overall["total"]["torrents"] == len(listed)


async def test_a_forced_torrent_counts_as_having_no_goal() -> None:
    result = await usage([seed(state="forcedUP", max_ratio=0.0)])
    assert result["overall"]["no_goal"]["torrents"] == 1


async def test_no_category_is_its_own_entry_and_not_a_name() -> None:
    result = await usage([seed("a", category=""), seed("b", category=None), seed("c")])
    none = entry(result, None)
    assert none["total"]["torrents"] == 2
    assert none["name"] is None
    assert none["uncategorized"] is True
    # A category that is really named like the placeholder is not mistaken for it.
    named = await usage([seed("a", category="(no category)")], {"(no category)": {}})
    [only] = [e for e in named["by_category"] if e["total"]["torrents"]]
    assert only["uncategorized"] is False
    assert "(no category)" in only["name"]


async def test_a_subcategory_counts_once_in_its_own_category_not_in_its_parent() -> None:
    result = await usage(
        [seed("a", category="tv/4k"), seed("b", category="tv"), seed("c", category="tv/4k")]
    )
    assert entry(result, "tv/4k")["total"]["torrents"] == 2
    assert entry(result, "tv")["total"]["torrents"] == 1
    assert result["overall"]["total"]["torrents"] == 3


async def test_a_category_with_no_torrents_is_there_with_nothing_and_one_not_listed_counts() -> (
    None
):
    result = await usage([seed("a", category="gone")])
    assert entry(result, "movies")["total"] == tally(0, 0, 0)
    assert entry(result, "gone")["total"]["torrents"] == 1


async def test_the_names_stay_as_they_were_and_the_entries_are_masked_the_same_way() -> None:
    result = await usage([seed("a")])
    assert result["categories"] == [
        "<<untrusted:qbittorrent.category.name>>movies<</>>",
        "<<untrusted:qbittorrent.category.name>>tv<</>>",
        "<<untrusted:qbittorrent.category.name>>tv/4k<</>>",
    ]
    assert entry(result, "tv")["name"] in result["categories"]


async def test_a_category_that_is_a_held_credential_is_masked_in_the_usage() -> None:
    secret = "fake-held-secret-0000"
    from mcparr.safety.redact import HeldSecrets, holding

    with holding(HeldSecrets([secret])):
        result = await usage([seed("a", category=f"x-{secret}")], {f"x-{secret}": {}})
    assert secret not in json.dumps(result)


async def test_torrents_that_share_files_are_counted_and_no_path_is_returned() -> None:
    listed = [
        seed("a", content_path="/data/one", size=GIB),
        seed("b", content_path="/data/one", size=GIB, category="movies"),
        seed("c", content_path="/data/two", size=2 * GIB),
        seed("d", content_path="/data/three", size=GIB),
        seed("e", content_path="/data/three", size=GIB),
        seed("f", content_path="/data/three", size=GIB),
    ]
    result = await usage(listed)
    assert result["overall"]["sharing_files"] == tally(5, 5 * GIB, 5 * GIB)
    assert entry(result, "movies")["sharing_files"]["torrents"] == 1  # its twin is in another
    assert entry(result, "tv")["sharing_files"]["torrents"] == 4
    assert "/data" not in json.dumps(result)


async def test_with_no_content_path_the_name_and_size_say_which_share() -> None:
    listed = [
        seed("same", content_path="", size=GIB),
        seed("same", content_path=None, size=GIB),
        seed("same", content_path="", size=2 * GIB),
        seed("other", content_path="", size=GIB),
        seed("", content_path="", size=GIB),
        seed("", content_path="", size=GIB),
    ]
    assert (await usage(listed))["overall"]["sharing_files"]["torrents"] == 2


async def test_torrents_with_no_size_yet_and_the_same_name_are_not_taken_to_share_files() -> None:
    listed = [seed("same", content_path="", size=0), seed("same", content_path="", size=0)]
    assert (await usage(listed))["overall"]["sharing_files"]["torrents"] == 0


async def test_a_path_and_a_name_that_look_alike_are_not_the_same_files() -> None:
    listed = [seed("a", content_path="a", size=GIB), seed("a", content_path="", size=GIB)]
    assert (await usage(listed))["overall"]["sharing_files"]["torrents"] == 0


async def test_the_answer_says_the_sizes_are_an_upper_bound_in_two_short_sentences() -> None:
    output, _ = await call(
        QBITTORRENT, "qbittorrent_categories", {CATEGORIES: CATS, INFO: [seed("a")]}
    )
    assert isinstance(output, qb.Categories)
    caution = output.caution
    assert caution.startswith(CAUTION_START)
    assert caution.count(". ") == 1  # two short sentences
    assert caution.endswith(".")
    for word in ("hard-linked", "cross-seeded", "snapshots", "recycle bin"):
        assert word in caution
    assert caution in output.text()
    spec = tool(QBITTORRENT, "qbittorrent_categories")
    for word in ("upper bound", "never what removing would free", "qbit_manage"):
        assert word in spec.description
    assert "free" not in caution.replace("would free", "")


async def test_the_answer_never_says_what_will_be_freed() -> None:
    output, _ = await call(
        QBITTORRENT,
        "qbittorrent_categories",
        {CATEGORIES: CATS, INFO: [seed("a", max_ratio=0.0)]},
    )
    shown = (dumped(output) + output.text()).lower()
    assert "will be freed" not in shown
    assert "reclaim" not in shown


async def test_entries_that_are_not_torrents_are_counted_not_hidden() -> None:
    result = await usage([seed("a"), "x", 5, None, ["y"]])
    assert result["overall"]["total"]["torrents"] == 1
    assert result["unreadable"] == 4


async def test_odd_sizes_count_the_torrent_and_add_nothing() -> None:
    result = await usage(
        [seed("a", size="big", completed=None), seed("b", size=-5, completed=True)]
    )
    assert result["overall"]["total"] == tally(2, 0, 0, 2)


async def test_the_largest_categories_come_first_and_the_most_shown_is_capped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(tq, "MAX_USAGES", 2)
    listed = [
        seed("a", category="s", size=GIB),
        seed("b", category="m", size=3 * GIB),
        seed("c", category="l", size=2 * GIB),
    ]
    result = await usage(listed, {})
    assert [e["name"].split(">>")[1].split("<<")[0] for e in result["by_category"]] == ["m", "l"]
    assert result["categories_not_shown"] == 1
    assert result["overall"]["total"]["torrents"] == 3


async def test_the_text_gives_sizes_a_reader_knows() -> None:
    output, _ = await call(
        QBITTORRENT,
        "qbittorrent_categories",
        {
            CATEGORIES: CATS,
            INFO: [seed("a", size=3 * GIB, max_ratio=1.0, ratio=2.0), seed("b", category="")],
        },
    )
    text = output.text()
    assert "all: 2 (4.0 GiB): goal reached 1 (3.0 GiB), no goal 1 (1.0 GiB)" in text
    assert "(no category): 1 (1.0 GiB)" in text


async def test_a_categories_list_of_the_wrong_shape_is_an_error_of_its_class() -> None:
    from mcparr.outbound.client import ServiceError
    from mcparr.tools.registry import UnexpectedAnswer

    for cats, listed, error in (
        ([], [], UnexpectedAnswer),
        ({}, {"a": 1}, ServiceError),
        ({}, "x", ServiceError),
    ):
        with pytest.raises(error):
            await call(QBITTORRENT, "qbittorrent_categories", {CATEGORIES: cats, INFO: listed})


# --- "reached" only where qBittorrent itself would act (#453 review) ------------------------------

YEAR = 525_600  # minutes


async def test_a_torrent_that_was_never_active_does_not_meet_an_inactive_limit() -> None:
    # qBittorrent writes the time added as last_activity when there was no activity, and its own
    # check then never meets the limit, so a torrent with last_activity at or before added_on is
    # not called reached by it.
    for last in (NOW - 200000, NOW - 300000):
        result = await goal(max_inactive_seeding_time=1, added_on=NOW - 200000, last_activity=last)
        assert result["status"] == "not_checked"
        assert result["inactive_time"]["why"] == "never_active"
        assert result["inactive_time"]["share"] is None
        assert result["why"] == "limit_unmeasured"


async def test_a_torrent_with_no_added_time_has_no_inactive_time_to_measure() -> None:
    result = await goal(max_inactive_seeding_time=1, added_on=None, last_activity=NOW - 9999)
    assert result["status"] == "not_checked"
    assert result["inactive_time"]["why"] == "no_value"


async def test_one_second_after_it_was_added_is_activity() -> None:
    result = await goal(max_inactive_seeding_time=1, added_on=NOW - 500, last_activity=NOW - 499)
    assert result["status"] == "reached"


async def test_another_limit_met_still_makes_a_never_active_torrent_reached() -> None:
    result = await goal(
        max_inactive_seeding_time=1,
        added_on=NOW - 200000,
        last_activity=NOW - 200000,
        max_ratio=1.0,
        ratio=2.0,
    )
    assert result["status"] == "reached"
    assert result["nearest"] == "ratio"


async def test_a_time_past_a_year_is_not_acted_on_by_4x_and_is_by_5x() -> None:
    long_seed: dict[str, Any] = {"max_seeding_time": 1, "seeding_time": YEAR * 60}
    four = await goal(**long_seed)
    assert four["status"] == "not_checked"
    assert four["seeding_time"]["why"] == "over_a_year"
    five = await goal(**long_seed, share_limit_action="Stop")
    assert five["status"] == "reached"
    just_under = await goal(max_seeding_time=1, seeding_time=(YEAR - 1) * 60 + 59)
    assert just_under["status"] == "reached"


async def test_an_inactive_time_past_a_year_is_not_acted_on_by_4x_either() -> None:
    old: dict[str, Any] = {
        "max_inactive_seeding_time": 1,
        "added_on": NOW - YEAR * 120,
        "last_activity": NOW - YEAR * 60 - 300,
    }
    four = await goal(**old)
    assert (four["status"], four["inactive_time"]["why"]) == ("not_checked", "over_a_year")
    assert (await goal(**old, share_limit_action="Remove"))["status"] == "reached"


async def inactive_with(date: str | None, **fields: Any) -> dict[str, Any]:
    output, _ = await call(
        QBITTORRENT,
        "qbittorrent_torrents",
        {INFO: dated([seed(max_inactive_seeding_time=10, **fields)], date), COUNT: b"1"},
    )
    assert isinstance(output, qb.Torrents)
    result: dict[str, Any] = filled(output.items[0].goal.model_dump())["inactive_time"]
    return result


async def test_the_clock_is_the_date_of_qbittorrent_s_answer_when_it_agrees_with_this_machine() -> (
    None
):
    first = await inactive_with(http_date(NOW), last_activity=NOW - 420)
    assert first["share"] == 0.5
    second = await inactive_with(http_date(NOW + 100), last_activity=NOW - 420)
    assert second["share"] == pytest.approx(400 / 600)


@pytest.mark.parametrize("off", [-3 * 86400, -86400, -SKEW - 1, SKEW + 1, 86400, 3 * 86400])
async def test_a_date_that_differs_from_this_machine_s_by_more_than_the_skew_is_not_trusted(
    off: int,
) -> None:
    # A proxy writes a Date of its own: one far ahead would make a goal reached too early, one far
    # behind too late, and neither is used.
    result = await inactive_with(http_date(NOW + off), last_activity=NOW - 100000)
    assert result["why"] == "no_clock"
    assert result["reached"] is None


@pytest.mark.parametrize("off", [-SKEW, SKEW])
async def test_a_date_at_the_edge_of_the_skew_is_trusted(off: int) -> None:
    result = await inactive_with(http_date(NOW + off), last_activity=NOW - 100000)
    assert result["reached"] is True


async def test_a_last_activity_after_the_clock_is_not_measured() -> None:
    result = await inactive_with(http_date(NOW), last_activity=NOW + 50)
    assert result["why"] == "no_clock"


@pytest.mark.parametrize(
    "date",
    [
        None,
        "",
        "not a date",
        "Tue, 99 Foo 2030 25:61:61 GMT",
        "Mon, 01 Jan 1990 00:00:00 GMT",
        "x" * 500,
    ],
)
async def test_without_a_date_that_is_one_the_inactive_time_is_not_measured(
    date: str | None,
) -> None:
    def answer(_: httpx.Request) -> httpx.Response:
        headers = {} if date is None else {"date": date}
        return httpx.Response(200, json=[seed(max_inactive_seeding_time=1)], headers=headers)

    output, _ = await call(QBITTORRENT, "qbittorrent_torrents", {INFO: answer, COUNT: b"1"})
    assert isinstance(output, qb.Torrents)
    goal_ = output.items[0].goal
    assert goal_.status == "not_checked"
    assert goal_.inactive_time.why == "no_clock"


async def test_a_date_with_no_zone_is_not_a_clock() -> None:
    moment = http_date(NOW)
    assert qb.clock_of(httpx.Headers({"date": moment})) == NOW
    assert qb.clock_of(httpx.Headers({"date": moment.replace("GMT", "-0000")})) is None


async def test_a_date_of_over_100_characters_is_not_read() -> None:
    from email.utils import parsedate_to_datetime

    moment = http_date(NOW)
    padded = f"{moment} (" + "x" * 90 + ")"
    assert len(padded) > 100
    assert parsedate_to_datetime(padded).timestamp() == NOW  # it would be read, were it short
    assert qb.clock_of(httpx.Headers({"date": padded})) is None
    assert qb.clock_of(httpx.Headers({"date": moment})) == NOW


async def test_the_categories_tool_measures_the_inactive_time_by_the_answer_s_date() -> None:
    torrent = seed(max_inactive_seeding_time=10, last_activity=NOW - 100000)
    for date, reached, unchecked in (
        (http_date(NOW), 1, 0),
        (None, 0, 1),
        (http_date(NOW + 9 * 86400), 0, 1),
    ):
        output, _ = await call(
            QBITTORRENT,
            "qbittorrent_categories",
            {CATEGORIES: CATS, INFO: dated([torrent], date)}
            if date
            else {
                CATEGORIES: CATS,
                INFO: lambda _: httpx.Response(200, json=[torrent]),
            },
        )
        assert isinstance(output, qb.Categories)
        assert output.overall is not None
        assert (output.overall.goal_reached.torrents, output.overall.not_checked.torrents) == (
            reached,
            unchecked,
        )


async def test_the_other_limits_do_not_need_a_clock() -> None:
    def answer(_: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[seed(max_ratio=1.0, ratio=2.0)])

    output, _ = await call(QBITTORRENT, "qbittorrent_torrents", {INFO: answer, COUNT: b"1"})
    assert isinstance(output, qb.Torrents)
    assert output.items[0].goal.status == "reached"


async def test_a_goal_that_is_not_checked_says_why() -> None:
    assert (await goal(state="moving", max_ratio=0.0))["why"] == "state"
    assert (
        await goal(
            share_limits_mode="Odd",
            max_ratio=1.0,
            ratio=2.0,
            max_seeding_time=100,
            seeding_time=60,
        )
    )["why"] == "mode"
    assert (await goal(max_ratio=None))["why"] == "limit_unknown"
    assert (await goal(max_ratio=1.0, ratio=-1))["why"] == "limit_unmeasured"
    assert (await goal(max_ratio=1.0, ratio=2.0))["why"] is None


async def test_the_words_say_what_a_goal_is_and_is_not() -> None:
    caution = tq.CAUTION
    for part in ("tracker", "minimum seeding time", "only stop", "goal_reached_by_action"):
        assert part in caution
    for name in ("qbittorrent_categories", "qbittorrent_torrents"):
        description = tool(QBITTORRENT, name).description
        assert "tracker's own rules" in description
        assert "only stop" in description
    assert "the goal its client will act on" not in (tq.Goal.__doc__ or "")
    assert "the limits set in its client" in (tq.Goal.__doc__ or "").replace("\n   ", " ")


async def test_the_torrents_past_their_goal_are_split_by_what_happens_there() -> None:
    def reached(name: str, action: object, size: int) -> dict[str, Any]:
        extra = {} if action == "absent" else {"share_limit_action": action}
        return seed(name, max_ratio=1.0, ratio=2.0, size=size, completed=size, **extra)

    listed = [
        reached("a", "Stop", GIB),
        reached("b", "Remove", 2 * GIB),
        reached("c", "RemoveWithContent", 3 * GIB),
        reached("d", "EnableSuperSeeding", 4 * GIB),
        reached("e", "absent", 5 * GIB),
        reached("f", "Default", 6 * GIB),
        reached("g", "Stop", GIB),
        seed("h", max_ratio=5.0, ratio=1.0, share_limit_action="Remove"),
    ]
    by = (await usage(listed))["overall"]["goal_reached_by_action"]
    assert by["stop"] == tally(2, 2 * GIB, 2 * GIB)
    assert by["remove"] == tally(1, 2 * GIB, 2 * GIB)
    assert by["remove_with_content"] == tally(1, 3 * GIB, 3 * GIB)
    assert by["super_seeding"] == tally(1, 4 * GIB, 4 * GIB)
    assert by["unknown"] == tally(2, 11 * GIB, 11 * GIB)
    reached_total = (await usage(listed))["overall"]["goal_reached"]
    assert sum(t["torrents"] for t in by.values()) == reached_total["torrents"] == 7


async def test_the_text_says_what_happens_at_the_goal() -> None:
    output, _ = await call(
        QBITTORRENT,
        "qbittorrent_categories",
        {CATEGORIES: CATS, INFO: [seed(max_ratio=0.0, share_limit_action="Stop")]},
    )
    assert "at the goal: stop 1" in output.text()


async def test_a_torrent_with_no_size_is_counted_and_flagged() -> None:
    result = await usage([seed("a", size=None), seed("b", size=GIB), seed("c", size="x")])
    assert result["overall"]["total"]["unsized"] == 2
    assert entry(result, "tv")["total"]["unsized"] == 2
    output, _ = await call(
        QBITTORRENT, "qbittorrent_categories", {CATEGORIES: CATS, INFO: [seed("a", size=None)]}
    )
    assert "1 with no size given" in output.text()


@pytest.mark.parametrize(
    ("past", "limit", "truncated"), [(1, 3, False), (3, 3, False), (4, 3, True)]
)
async def test_past_goal_is_truncated_by_those_past_it_not_by_those_listed(
    past: int, limit: int, truncated: bool
) -> None:
    # Ten are listed, more than the limit: the page is cut only if more are past their goal.
    library = [seed(f"n{i}", max_ratio=1.0, ratio=2.0 if i < past else 0.1) for i in range(10)]
    output, _ = await call(
        QBITTORRENT, "qbittorrent_torrents", {INFO: library}, {"past_goal": True, "limit": limit}
    )
    assert isinstance(output, qb.Torrents)
    assert output.truncated is truncated
    assert output.returned == min(past, limit)


async def test_a_list_larger_than_is_read_gives_the_names_and_says_the_sizes_were_not_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcparr.outbound import client as outbound

    monkeypatch.setattr(outbound, "MAX_STREAMED_BYTES", 2000)
    output, _ = await call(
        QBITTORRENT,
        "qbittorrent_categories",
        {CATEGORIES: CATS, INFO: [seed(f"t{i}") for i in range(50)]},
    )
    assert isinstance(output, qb.Categories)
    assert len(output.categories) == 3
    assert output.overall is None
    assert output.by_category == []
    assert output.sizes_note == tq.SIZES_NOT_READ
    assert "sizes were not read" in output.text()


@pytest.mark.timing
async def test_the_torrent_list_is_read_as_it_arrives_so_a_large_library_is_not_refused() -> None:
    # 20,000 torrents are far over the 16 MiB a whole answer may be, and are counted all the same.
    library = _library(20_000)
    wire = len(json.dumps(library).encode())
    assert wire > DEFAULT_MAX_RESPONSE_BYTES
    started = time.perf_counter()
    output, context = await call(
        QBITTORRENT, "qbittorrent_categories", {CATEGORIES: CATS, INFO: library}
    )
    assert time.perf_counter() - started < 10.0
    assert isinstance(output, qb.Categories)
    assert output.overall is not None
    assert output.overall.total.torrents == 20_000
    assert sum(r.url.path == INFO for r in context.sent) == 1
    started = time.perf_counter()
    listed, _ = await call(
        QBITTORRENT,
        "qbittorrent_torrents",
        {INFO: library},
        {"past_goal": True, "limit": 200},
    )
    assert time.perf_counter() - started < 10.0
    assert isinstance(listed, qb.Torrents)
    assert listed.returned == 200
    assert {t.goal.status for t in listed.items} == {"reached"}
    assert listed.note is None


# --- the request list does not grow -----------------------------------------------------------


def test_the_request_list_has_the_rules_it_had() -> None:
    assert [(r.name, r.method, r.path) for r in REQUESTS.rules] == [
        ("login", "POST", "/api/v2/auth/login"),
        ("version", "GET", "/api/v2/app/version"),
        ("transfer", "GET", "/api/v2/transfer/info"),
        ("torrents", "GET", INFO),
        ("count", "GET", "/api/v2/torrents/count"),
        ("categories", "GET", CATEGORIES),
        ("log", "GET", "/api/v2/log/main"),
        ("tags", "GET", "/api/v2/torrents/tags"),
    ]
    torrents_rule = next(r for r in REQUESTS.rules if r.name == "torrents")
    assert torrents_rule.free_query == {"filter", "category", "limit"}
    assert torrents_rule.fixed_query == {"sort": "added_on", "reverse": "true"}


async def test_the_categories_and_torrents_tools_send_only_reads_the_list_already_held() -> None:
    allowed = {
        ("POST", "/api/v2/auth/login"),
        ("GET", INFO),
        ("GET", CATEGORIES),
        ("GET", "/api/v2/torrents/count"),
    }
    for name, args in (
        ("qbittorrent_categories", {}),
        ("qbittorrent_torrents", {}),
        ("qbittorrent_torrents", {"past_goal": True}),
    ):
        _, context = await call(
            QBITTORRENT,
            name,
            {INFO: [seed(max_ratio=0.0)], CATEGORIES: CATS, "/api/v2/torrents/count": b"1"},
            args,
        )
        sent = {(r.method, r.url.path) for r in context.sent}
        assert sent <= allowed
        assert all(r.method == "GET" for r in context.sent if r.url.path != "/api/v2/auth/login")
        assert ("GET", INFO) in sent


async def test_the_categories_tool_reads_the_torrent_list_once_with_no_filter_or_limit() -> None:
    _, context = await call(
        QBITTORRENT, "qbittorrent_categories", {CATEGORIES: CATS, INFO: [seed()]}
    )
    infos = [r for r in context.sent if r.url.path == INFO]
    assert len(infos) == 1
    assert dict(infos[0].url.params) == {"sort": "added_on", "reverse": "true"}
    assert [r.url.path for r in context.sent].count(CATEGORIES) == 1
    # One login for both reads.
    assert context.sent[0].url.path == "/api/v2/auth/login"
    assert sum(r.url.path == "/api/v2/auth/login" for r in context.sent) == 1


def test_the_categories_tool_names_exactly_the_two_rules_it_reads() -> None:
    spec = tool(QBITTORRENT, "qbittorrent_categories")
    assert spec.requests == ("categories", "torrents")
    rules = {r.name for r in QBITTORRENT.narrowed(spec.requests).rules}
    assert rules == {"login", "categories", "torrents"}


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("POST", "/api/v2/torrents/stop"),
        ("POST", "/api/v2/torrents/pause"),
        ("POST", "/api/v2/torrents/delete"),
        ("POST", "/api/v2/torrents/setShareLimits"),
        ("POST", "/api/v2/torrents/setShareLimitsAction"),
        ("POST", "/api/v2/torrents/recheck"),
        ("POST", "/api/v2/torrents/reannounce"),
        ("GET", "/api/v2/torrents/trackers"),
        ("GET", "/api/v2/app/preferences"),
    ],
)
async def test_no_route_that_changes_a_torrent_or_asks_a_tracker_is_reachable_from_the_tools(
    method: str, path: str
) -> None:
    from mcparr.outbound.rules import RequestNotAllowed

    for name in ("qbittorrent_categories", "qbittorrent_torrents"):
        spec = tool(QBITTORRENT, name)
        narrowed = QBITTORRENT.narrowed(spec.requests)
        with pytest.raises(RequestNotAllowed):
            narrowed.match(httpx.Request(method, f"http://192.0.2.10:8080{path}"))


# --- the general parts the other clients can use ----------------------------------------------


def test_the_shared_torrent_and_page_are_what_they_were_for_a_client_with_no_goal() -> None:
    assert set(tq.Torrent.model_fields) == {
        "name",
        "download",
        "category",
        "state",
        "standing",
        "progress",
        "ratio",
        "size",
        "seeding_time",
        "added",
        "completed",
        "last_activity",
        "tracker",
        "private",
    }
    assert set(tq.Torrents.model_fields) - {"left_out", "notes"} == {
        "instance",
        "total",
        "returned",
        "truncated",
        "items",
        "note",
    }
    assert set(tq.Categories.model_fields) - {"left_out", "notes"} == {"instance", "categories"}


def test_the_shared_text_of_a_page_is_unchanged_for_a_client_with_no_goal() -> None:
    class Page(tq.Torrents):
        kind = "faketorrent"

    item = tq.Torrent(
        name="n",
        category=None,
        state="Seeding",
        progress=1.0,
        ratio=2.0,
        size=None,
        seeding_time=None,
        added=None,
        completed=None,
        last_activity=None,
        tracker="t.example.org",
        private=None,
    )
    page = Page(instance="main", total=1, returned=1, truncated=False, items=[item])
    assert (
        page.text()
        == "faketorrent main: 1 of 1 torrents\nn [Seeding] 100%, ratio 2.0, t.example.org"
    )


@pytest.mark.parametrize(
    ("raw", "scale", "expected"),
    [
        (-1, None, ("none", None)),
        (-1.0, 60, ("none", None)),
        (0, None, ("set", 0.0)),
        (2.5, None, ("set", 2.5)),
        (3, 60, ("set", 180.0)),
        (0, 60, ("set", 0.0)),
        (1.5, 60, ("unknown", None)),
        (-2, None, ("unknown", None)),
        (-1.5, None, ("unknown", None)),
        (None, None, ("unknown", None)),
        ("1", None, ("unknown", None)),
        (True, None, ("unknown", None)),
        (math.inf, None, ("unknown", None)),
        (math.nan, None, ("unknown", None)),
    ],
)
def test_read_limit(raw: object, scale: int | None, expected: tuple[str, float | None]) -> None:
    got = tq.read_limit(raw, seconds_per_unit=scale)
    assert (got.state, got.value) == expected


@pytest.mark.parametrize(
    ("size", "text"),
    [
        (0, "0 B"),
        (1023, "1023 B"),
        (1024, "1.0 KiB"),
        (1536 * 1024, "1.5 MiB"),
        (GIB, "1.0 GiB"),
        (3 * 1024**4, "3.0 TiB"),
        (5000 * 1024**4, "5000.0 TiB"),
    ],
)
def test_size_text(size: int, text: str) -> None:
    assert tq.size_text(size) == text


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(0, "0s"), (59, "59s"), (60, "1m"), (3660, "1h 1m"), (86400, "1d 0h"), (200000, "2d 7h")],
)
def test_duration_text(seconds: int, text: str) -> None:
    assert tq.duration_text(seconds) == text


def test_usage_of_counts_a_row_once_and_a_shared_group_in_each_category() -> None:
    rows = [
        tq.Row("a", "reached", 10, 10, ("p", 1)),
        tq.Row("b", "reached", 10, 10, ("p", 1)),
        tq.Row(None, "none", 5, 5, None),
    ]
    overall, shown, left = tq.usage_of(rows, ["a", "b", "c"], lambda c: c.upper())
    assert overall.total.torrents == 3
    assert overall.sharing_files.torrents == 2
    # Largest first; at equal size a named category before "no category" and the names in order.
    assert [(u.name, u.uncategorized) for u in shown] == [
        ("A", False),
        ("B", False),
        (None, True),
        ("C", False),
    ]
    assert left == 0


# --- size and time: 5,000 torrents in one call ------------------------------------------------


def _library(count: int) -> list[dict[str, Any]]:
    """Torrents the size of a real list's: about 2 KB each as JSON, with a magnet link."""
    states = SEEDING + DOWNLOADING[:2] + ["forcedUP"]
    return [
        seed(
            f"Some.Show.S{i % 40:02d}E{i % 24:02d}.1080p.WEB-DL.x265-GROUP{i}",
            state=states[i % len(states)],
            category=("tv", "movies", "tv/4k", "")[i % 4],
            ratio=(i % 50) / 10,
            max_ratio=2.0 if i % 3 else -1,
            max_seeding_time=(1440 if i % 5 else -1),
            seeding_time=(i * 37) % 200000,
            size=(i % 90 + 1) * 100_000_000,
            completed=(i % 90 + 1) * 100_000_000,
            content_path=f"/data/torrents/{i % 4000}/Some.Show.{i}",
            magnet_uri="magnet:?xt=urn:btih:8c212779b4abde7c6bc608063a0d008b7e40ce32"
            f"&dn=Some.Show.{i}&tr=https%3A%2F%2Ftracker.example.org%2Fannounce"
            "&tr=udp%3A%2F%2Fopen.example.net%3A1337%2Fannounce",
            tracker="https://tracker.example.org:443/announce",
            hash=f"{i:040x}",
            infohash_v1=f"{i:040x}",
            infohash_v2="",
            tags="a, b",
            save_path=f"/data/torrents/{i % 4000}",
            download_path="/data/incomplete",
            root_path=f"/data/torrents/{i % 4000}/Some.Show.{i}",
            comment="Uploaded by someone",
            created_by="mktorrent 1.1",
            dlspeed=0,
            upspeed=i % 5000,
            num_seeds=i % 30,
            num_complete=i % 300,
            num_leechs=i % 5,
            num_incomplete=i % 50,
            popularity=0.5,
            reannounce=1000,
            availability=-1,
            time_active=i * 100,
            auto_tmm=False,
            force_start=False,
            seq_dl=False,
            f_l_piece_prio=False,
            super_seeding=False,
            dl_limit=0,
            up_limit=0,
            downloaded=i * 1000,
            uploaded=i * 2000,
            downloaded_session=0,
            uploaded_session=0,
            amount_left=0,
            completion_on=NOW - 1000,
            eta=8640000,
            has_metadata=True,
            private=bool(i % 2),
            pieces_have=1000,
            pieces_num=1000,
            piece_size=4194304,
            total_wasted=0,
            trackers_count=2,
            connections_count=0,
            connections_limit=100,
            queue_position=i,
            seen_complete=NOW,
            creation_date=NOW - 5000,
            share_limits_mode="MatchAny",
            share_limit_action="Stop",
            max_inactive_seeding_time=-1,
        )
        for i in range(count)
    ]


def test_the_fixture_library_is_a_realistic_size() -> None:
    wire = len(json.dumps(_library(5000)).encode())
    assert 8_000_000 < wire < DEFAULT_MAX_RESPONSE_BYTES  # 5,000 torrents fit what a call may read


@pytest.mark.timing
async def test_5000_torrents_are_counted_in_one_call_within_the_time_a_call_takes() -> None:
    library = _library(5000)
    started = time.perf_counter()
    output, context = await call(
        QBITTORRENT, "qbittorrent_categories", {CATEGORIES: CATS, INFO: library}
    )
    took = time.perf_counter() - started
    assert took < 5.0, took
    dump = output.model_dump()
    assert dump["overall"]["total"]["torrents"] == 5000
    assert dump["unreadable"] == 0
    assert len(json.dumps(dump)) < 256 * 1024  # the server's result limit
    assert sum(r.url.path == INFO for r in context.sent) == 1


@pytest.mark.timing
@pytest.mark.parametrize("past_goal", [False, True])
async def test_5000_torrents_are_listed_in_one_call_within_the_time_a_call_takes(
    past_goal: bool,
) -> None:
    library = _library(5000)
    started = time.perf_counter()
    output, _ = await call(
        QBITTORRENT,
        "qbittorrent_torrents",
        {INFO: library, "/api/v2/torrents/count": b"5000"},
        {"limit": 200, "past_goal": past_goal},
    )
    took = time.perf_counter() - started
    assert took < 10.0, took
    assert isinstance(output, qb.Torrents)
    assert output.returned == 200
    assert output.note is None
    assert len(json.dumps(output.model_dump(mode="json"))) < 1024 * 1024
    if past_goal:
        assert {t.goal.status for t in output.items} == {"reached"}
