"""How many changes may be made, how often a person is asked, and what pauses a tool."""

from __future__ import annotations

import contextlib
import dataclasses
import math
import random
import re
import sqlite3
import threading
import time
from pathlib import Path

import pytest

from mcparr.writes import limits as limits_module
from mcparr.writes.classes import ActionClass
from mcparr.writes.journal import HEAD_FILE, HEALTH_DISK, MIN_FREE_BYTES, Refused, new_attempt
from mcparr.writes.limits import (
    DEFAULT_CAPS,
    MAX_MINUTES,
    Caps,
    Limit,
    Limits,
    LimitSettings,
    Reason,
    Refusal,
    Subject,
    target_reference,
)
from writes.journal_rig import hand_edit
from writes.limits_rig import SUBJECT, Server, caps, entry, settings


def other(**changes: object) -> Subject:
    return dataclasses.replace(SUBJECT, **changes)  # type: ignore[arg-type]


def limit(found: Refusal | None) -> Limit | None:
    return None if found is None else found.limit


# --- caps ----------------------------------------------------------------------------------------


@pytest.mark.parametrize("cls", list(ActionClass))
def test_each_class_stops_at_its_default_hourly_cap(tmp_path: Path, cls: ActionClass) -> None:
    server = Server(tmp_path)
    cap = DEFAULT_CAPS[cls].per_hour
    assert cap is not None
    subject = other(action_class=cls)
    for _ in range(cap):
        assert server.send(subject) is None
    assert limit(server.send(subject)) is Limit.HOURLY
    assert server.refused_by(subject) is Limit.HOURLY
    assert limit(server.limits.preview(subject)) is Limit.HOURLY
    assert len(server.rig.requests) == cap


def test_the_defaults_are_the_published_ones() -> None:
    assert dict(DEFAULT_CAPS) == {
        ActionClass.LOCAL: Caps(60, 300),
        ActionClass.EXTERNAL: Caps(20, 100),
        ActionClass.INDEXER: Caps(20, 100),
        ActionClass.DESTRUCTIVE: Caps(3, 10),
    }
    found = LimitSettings()
    assert (found.preview_per_hour, found.prompt_per_hour) == (300, 6)
    assert (found.cooldown_minutes, found.pause_minutes, found.bulk_max) == (10, 60, 25)


def test_the_day_cap_holds_after_the_hour_has_passed(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(caps=caps(2, 3)))
    assert server.send() is None
    assert server.send() is None
    server.tick(3600)
    assert server.send() is None
    found = server.send()
    assert found is not None
    assert found.limit is Limit.DAILY
    assert found.ends_in == pytest.approx(86400 - 3600)
    server.tick(86400 - 3600)
    assert server.send() is None


def test_a_cap_is_counted_by_token_and_by_class(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(caps=caps(1)))
    assert server.send() is None
    assert server.send(other(token_id="t_other")) is None
    assert server.send(other(action_class=ActionClass.EXTERNAL)) is None
    assert limit(server.send(other(tool="another", instance="second"))) is Limit.HOURLY


@pytest.mark.parametrize("outcome", ["", "applied", "failed", "unknown", "applied_unverified"])
def test_a_change_counts_however_it_ended(tmp_path: Path, outcome: str) -> None:
    server = Server(tmp_path, settings(caps=caps(1), pause_minutes=None))
    assert server.send(outcome=outcome) is None
    assert limit(server.send()) is Limit.HOURLY


def test_refusals_by_a_limit_or_before_a_token_count_for_nothing(tmp_path: Path) -> None:
    server = Server(tmp_path, LimitSettings(caps=caps(1)))
    for reason in (Reason.LIMIT, Reason.GATE):
        for _ in range(4):
            server.record("refused", reason=reason)
    assert server.limits.preview(SUBJECT) is None
    assert server.limits.prompt(other(attempt=new_attempt())) is None
    assert server.send() is None


def test_refusals_that_count_for_nothing_are_not_even_read(tmp_path: Path) -> None:
    """A caller that loops on a refusal makes no check slower."""
    server = Server(tmp_path)
    for detail in ("limit", "gate", "limit; held_value_removed", "gate; held_value_removed"):
        server.record("refused", detail=detail)
    server.record("refused", reason=Reason.TOO_FAST)
    with server.rig.db.transaction() as conn:
        found = conn.execute(limits_module._SELECT, (0.0,)).fetchall()
    assert [row[-1] for row in found] == ["too_fast"]


def test_the_counts_survive_a_restart(tmp_path: Path) -> None:
    first = Server(tmp_path, settings(caps=caps(2)))
    assert first.send() is None
    assert first.send() is None
    first.rig.lease.release()
    second = Server(tmp_path, settings(caps=caps(2)), name="server-b")
    assert limit(second.send()) is Limit.HOURLY


def test_a_cap_opens_again_when_the_oldest_change_is_an_hour_old(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(caps=caps(2)))
    assert server.send() is None
    server.tick(600)
    assert server.send() is None
    found = server.send()
    assert found is not None
    assert found.ends_in == pytest.approx(3000)
    assert found.message == (
        "Refused by a limit: changes per hour for this class. Nothing was sent."
        " It ends in about 50 minutes."
    )
    server.tick(2999)
    assert limit(server.send()) is Limit.HOURLY
    server.tick(1)
    assert server.send() is None


def test_a_cap_of_none_allowed_has_no_end(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(caps=caps(0)))
    found = server.send()
    assert found is not None
    assert (found.limit, found.ends_in) == (Limit.HOURLY, None)
    assert "0" not in found.message
    assert "ends" not in found.message


def test_a_cap_switched_off_allows_more_than_its_default(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(caps=caps(None, None), pause_minutes=None))
    for _ in range(70):
        assert server.send() is None


def test_an_unreadable_token_or_class_counts_against_everyone(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(caps=caps(1)))
    server.rig.journal.append_sending(
        new_attempt(), entry(SUBJECT, token_id="not a word", action_class=None), server.rig.lease
    )
    assert limit(server.send(other(token_id="t_other"))) is Limit.HOURLY


def test_a_send_needs_an_attempt_and_a_target(tmp_path: Path) -> None:
    server = Server(tmp_path)
    check = server.limits.check(other(attempt="", identity="x"))
    with server.rig.db.transaction() as conn:
        assert check(conn) is not None
    check = server.limits.check(other(attempt=new_attempt(), identity=""))
    with server.rig.db.transaction() as conn:
        assert check(conn) is not None
        assert check.refusal == Refusal(Limit.CALL)


# --- the last free place -------------------------------------------------------------------------


def test_of_many_tasks_one_takes_the_last_place(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(caps=caps(3)))
    assert server.send() is None
    assert server.send() is None
    results: list[Refusal | None] = []
    start = threading.Barrier(8)

    def run() -> None:
        start.wait(10)
        results.append(server.send())

    threads = [threading.Thread(target=run) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert [limit(found) for found in results].count(None) == 1
    assert len(results) == 8
    assert len(server.rig.requests) == 3


# --- clocks --------------------------------------------------------------------------------------


def test_a_clock_set_forward_opens_nothing_while_the_server_runs(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(caps=caps(2)))
    assert server.send() is None
    assert server.send() is None
    server.step_wall(10 * 86400)
    assert limit(server.send()) is Limit.HOURLY
    # And it does not lock for ever: the monotonic clock ends it.
    server.tick(3600)
    assert server.send() is None


def test_a_clock_set_back_opens_nothing(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(caps=caps(1)))
    assert server.send() is None
    server.step_wall(-7200)
    assert server.refused_by() is Limit.HOURLY
    restarted = Limits(
        server.rig.db,
        settings=lambda: server.settings,
        wall=server.rig.wall,
        monotonic=server.rig.mono,
    )
    assert limit(restarted.confirm(SUBJECT)) is Limit.HOURLY


@pytest.mark.parametrize("value", [math.nan, math.inf])
def test_a_clock_that_cannot_be_read_refuses(tmp_path: Path, value: float) -> None:
    server = Server(tmp_path)
    server.rig.wall.now = value
    assert server.refused_by() is Limit.CLOCK


def test_what_was_observed_is_kept_over_a_clock_set_forward(tmp_path: Path) -> None:
    server = Server(tmp_path, settings())
    server.record("declined")
    server.record("declined")
    server.record("declined")
    server.limits.observe()
    server.step_wall(10 * 86400)
    assert server.refused_by() is Limit.BREAKER


# --- the wait after the same thing ---------------------------------------------------------------

THINGS = (("ref-first", "Fake First"), ("ref-second", "Fake Second"))


def repeat(*things: tuple[str, str]) -> Subject:
    return other(apart=things, apart_seconds=600.0, apart_words="fake wait.", sends=len(things))


@pytest.mark.parametrize("order", [1, -1], ids=["older first", "younger first"])
def test_of_several_too_soon_the_longest_wait_is_told(tmp_path: Path, order: int) -> None:
    server = Server(tmp_path)
    assert server.send(repeat(THINGS[0])) is None
    server.tick(300)
    assert server.send(repeat(THINGS[1])) is None
    server.tick(60)
    both = repeat(*THINGS[::order])
    found = server.limits.apart(both)
    assert found is not None
    assert (found.ends_in, found.words) == (540.0, "Fake Second: fake wait.")
    assert found.again == "Ask again in about 9 minutes."
    server.tick(540)
    assert server.limits.apart(both) is None


def test_one_alone_too_soon_is_told_without_its_name(tmp_path: Path) -> None:
    server = Server(tmp_path)
    assert server.send(repeat(THINGS[0])) is None
    server.tick(60)
    found = server.limits.apart(repeat(THINGS[0]))
    assert found is not None
    assert (found.ends_in, found.words) == (540.0, "fake wait.")


@pytest.mark.parametrize("order", [1, -1], ids=["untold first", "told first"])
def test_of_several_too_soon_one_wait_that_cannot_be_told_leaves_none_told(
    tmp_path: Path, order: int
) -> None:
    server = Server(tmp_path)
    assert server.send(repeat(THINGS[0])) is None
    # The clocks no longer agree on the first one's age, and do on the second's.
    server.step_wall(100)
    assert server.send(repeat(THINGS[1])) is None
    found = server.limits.apart(repeat(*THINGS[::order]))
    assert found is not None
    assert (found.ends_in, found.words) == (None, "Fake First: fake wait.")
    assert found.again == "Ask again in a few minutes."


# --- the preview budget --------------------------------------------------------------------------


def test_the_preview_budget_counts_allowed_previews_by_token(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(preview_per_hour=2))
    server.settings = settings(preview_per_hour=2, caps=caps(0))
    for _ in range(5):
        assert limit(server.limits.preview(SUBJECT)) is Limit.HOURLY
    server.settings = settings(preview_per_hour=2)
    assert server.limits.preview(SUBJECT) is None
    server.tick(60)
    assert server.limits.preview(SUBJECT) is None
    found = server.limits.preview(SUBJECT)
    assert found is not None
    assert found.limit is Limit.PREVIEWS
    assert found.ends_in == pytest.approx(3540)
    assert server.limits.preview(other(token_id="t_other")) is None
    assert server.limits.confirm(SUBJECT) is None
    server.tick(3540)
    assert server.limits.preview(SUBJECT) is None


def test_no_preview_budget_allows_none_and_off_allows_all(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(preview_per_hour=0))
    assert limit(server.limits.preview(SUBJECT)) is Limit.PREVIEWS
    server.settings = settings(preview_per_hour=None)
    assert all(server.limits.preview(SUBJECT) is None for _ in range(400))


# --- the prompt budget ---------------------------------------------------------------------------


def asking() -> Subject:
    return other(attempt=new_attempt())


def test_a_person_is_asked_six_times_an_hour_whatever_the_answer(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(pause_minutes=None))
    first = asking()
    for subject in [first, *(asking() for _ in range(5))]:
        assert server.limits.prompt(subject) is None
    found = server.limits.prompt(asking())
    assert found is not None
    assert found.limit is Limit.PROMPTS
    assert found.ends_in == pytest.approx(3600)
    # The same prompt again, and its answer, are not another one.
    server.record("cancelled", first)
    assert server.limits.prompt(first) is None
    assert server.limits.prompt(other(token_id="t_other", attempt=new_attempt())) is None
    server.tick(3600)
    assert server.limits.prompt(asking()) is None


def test_a_question_still_open_counts_after_a_restart(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(prompt_per_hour=1))
    server.record("asked")
    assert limit(server.limits.prompt(asking())) is Limit.PROMPTS


@pytest.mark.parametrize("answer", ["declined", "cancelled", "timed_out"])
def test_a_question_and_its_answer_count_once(tmp_path: Path, answer: str) -> None:
    server = Server(tmp_path, settings(prompt_per_hour=2))
    first = asking()
    assert server.limits.prompt(first) is None
    server.record("asked", first)
    server.record(answer, first)
    assert server.limits.prompt(asking()) is None
    assert limit(server.limits.prompt(asking())) is Limit.PROMPTS


def test_a_confirmed_change_shares_its_questions_attempt(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(prompt_per_hour=2))
    first = asking()
    server.record("asked", first)
    assert server.send(first, confirmed_by="person-elicitation") is None
    assert server.limits.prompt(asking()) is None
    assert limit(server.limits.prompt(asking())) is Limit.PROMPTS


def test_a_recorded_question_counts_for_its_own_token_only(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(prompt_per_hour=1))
    server.record("asked")
    assert server.limits.prompt(other(token_id="t_other", attempt=new_attempt())) is None


def test_a_question_recorded_is_not_an_outcome(tmp_path: Path) -> None:
    server = Server(tmp_path, LimitSettings())
    for _ in range(4):
        server.record("asked")
    assert server.send() is None


def test_what_is_allowed_is_counted_before_it_is_read_back(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(caps=caps(1), prompt_per_hour=1))
    subject = other(attempt=new_attempt())
    check = server.limits.check(subject)
    with server.rig.db.transaction() as conn:
        assert check(conn) is None
    # Nothing was recorded, and the place is taken all the same, also over a clock step.
    server.step_wall(10 * 86400)
    assert server.refused_by() is Limit.HOURLY


def test_a_place_not_read_back_pauses_its_target(tmp_path: Path) -> None:
    server = Server(tmp_path, LimitSettings())
    check = server.limits.check(other(attempt=new_attempt()))
    with server.rig.db.transaction() as conn:
        assert check(conn) is None
    assert server.refused_by() is Limit.COOLDOWN
    assert server.refused_by(other(identity="id-2")) is None


def test_a_change_read_back_keeps_the_time_it_was_allowed(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(caps=caps(1)))
    assert server.send() is None
    server.step_wall(7200)
    server.limits.observe()
    assert server.refused_by() is Limit.HOURLY


def test_of_many_tasks_one_takes_the_last_prompt(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(prompt_per_hour=1))
    results: list[Refusal | None] = []
    start = threading.Barrier(8)

    def run() -> None:
        start.wait(10)
        results.append(server.limits.prompt(asking()))

    threads = [threading.Thread(target=run) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert [limit(found) for found in results].count(None) == 1


def test_a_prompt_needs_an_attempt(tmp_path: Path) -> None:
    assert limit(Server(tmp_path).limits.prompt(SUBJECT)) is Limit.CALL


def test_a_target_in_its_pause_is_not_asked_about(tmp_path: Path) -> None:
    server = Server(tmp_path, LimitSettings())
    server.record("declined")
    assert limit(server.limits.prompt(asking())) is Limit.COOLDOWN


# --- the cooldown --------------------------------------------------------------------------------


def test_a_target_is_left_alone_for_ten_minutes(tmp_path: Path) -> None:
    server = Server(tmp_path, LimitSettings())
    assert server.send() is None
    found = server.send()
    assert found is not None
    assert found.limit is Limit.COOLDOWN
    assert found.ends_in == pytest.approx(600)
    assert server.send(other(identity="id-2")) is None
    assert server.send(other(instance="second")) is None
    assert server.send(other(action_class=ActionClass.EXTERNAL)) is None
    server.tick(599)
    assert limit(server.send()) is Limit.COOLDOWN
    server.tick(1)
    assert server.send() is None


def test_another_callers_pause_has_no_end_to_tell(tmp_path: Path) -> None:
    server = Server(tmp_path, LimitSettings())
    assert server.send() is None
    found = server.send(other(token_id="t_other", tool="another"))
    assert found == Refusal(Limit.COOLDOWN, None)


GENERAL = "Refused by a limit: a pause for this target. Nothing was sent."
OTHERS = other(token_id="t_other")
ENDS: list[tuple[str, Reason | None, str]] = [
    ("declined", None, "the last question about it ended in a no"),
    ("cancelled", None, "the last question about it was cancelled"),
    ("timed_out", None, "the last question about it was not answered"),
    ("refused", Reason.TOO_FAST, "the last try was refused"),
]


@pytest.mark.parametrize(("event", "reason", "why"), ENDS)
def test_a_callers_own_pause_says_why(
    tmp_path: Path, event: str, reason: Reason | None, why: str
) -> None:
    server = Server(tmp_path, LimitSettings())
    server.record(event, reason=reason)
    found = server.limits.confirm(SUBJECT)
    assert found is not None
    assert found.message == (
        f"{GENERAL} It ends in about 10 minutes. The pause is there because {why}."
    )


@pytest.mark.parametrize("outcome", ["", "applied", "failed", "unknown", "applied_unverified"])
@pytest.mark.parametrize(
    ("seconds", "ago"),
    [(0, "less than a minute"), (60, "1 minute"), (179, "2 minutes")],
)
def test_a_pause_after_a_change_says_how_long_ago_it_was_tried(
    tmp_path: Path, outcome: str, seconds: int, ago: str
) -> None:
    server = Server(tmp_path, LimitSettings())
    assert server.send(outcome=outcome) is None
    server.tick(seconds)
    found = server.limits.confirm(SUBJECT)
    assert found is not None
    assert found.why == f"a change to it was tried {ago} ago"


@pytest.mark.parametrize(
    ("event", "reason"), [(event, reason) for event, reason, _ in ENDS] + [("sending", None)]
)
@pytest.mark.parametrize("own_before", [False, True])
def test_another_callers_pause_says_nothing_of_that_caller(
    tmp_path: Path, event: str, reason: Reason | None, own_before: bool
) -> None:
    server = Server(tmp_path, LimitSettings())
    if own_before:
        server.record("declined")
        server.tick(60)
    if event == "sending":
        # Sent past the pause that this caller's own row started.
        server.tick(600 if own_before else 0)
        assert server.send(OTHERS) is None
    else:
        server.record(event, OTHERS, reason=reason)
    found = server.limits.confirm(SUBJECT)
    assert found is not None
    assert found.message == GENERAL


def test_no_reason_is_given_from_a_row_whose_target_cannot_be_told(tmp_path: Path) -> None:
    server = Server(tmp_path, LimitSettings())
    server.record("declined", target_ref=None)
    found = server.limits.confirm(SUBJECT)
    assert found is not None
    assert found.limit is Limit.COOLDOWN
    assert found.why is None


@pytest.mark.parametrize(
    ("event", "reason"),
    [
        ("declined", None),
        ("cancelled", None),
        ("timed_out", None),
        ("refused", Reason.TOO_FAST),
        ("refused", Reason.ELICIT_ERROR),
        ("refused", Reason.NO_FORM),
        ("refused", None),
    ],
)
def test_every_prompt_outcome_starts_the_pause(
    tmp_path: Path, event: str, reason: Reason | None
) -> None:
    server = Server(tmp_path, LimitSettings())
    server.record(event, reason=reason)
    assert limit(server.send()) is Limit.COOLDOWN


@pytest.mark.parametrize("reason", [Reason.AFTER_TOKEN, Reason.LIMIT, Reason.GATE])
def test_a_refusal_that_is_no_prompt_outcome_starts_no_pause(
    tmp_path: Path, reason: Reason
) -> None:
    server = Server(tmp_path, LimitSettings())
    server.record("refused", reason=reason)
    assert server.send() is None


def test_a_row_with_no_target_pauses_every_target(tmp_path: Path) -> None:
    server = Server(tmp_path, LimitSettings())
    server.record("declined", target_ref=None)
    assert limit(server.send(other(identity="id-2"))) is Limit.COOLDOWN


def test_the_pause_for_a_target_can_be_switched_off(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(cooldown_minutes=None))
    assert server.send() is None
    assert server.send() is None


def test_the_reference_names_the_instance_and_the_target() -> None:
    assert re.fullmatch("[0-9a-f]{32}", target_reference("main", "id-1"))
    assert target_reference("a", "bc") != target_reference("ab", "c")


def test_a_masked_instance_or_target_name_does_not_merge_targets(tmp_path: Path) -> None:
    server = Server(tmp_path, LimitSettings())
    one = other(instance="secret-name", identity="secret-name/1")
    two = other(instance="secret-name", identity="secret-name/2")
    assert server.send(one, target="secret-name one") is None
    assert server.send(two, target="secret-name two") is None
    assert limit(server.send(one)) is Limit.COOLDOWN


# --- the breaker ---------------------------------------------------------------------------------


def fail(server: Server, how: str, subject: Subject = SUBJECT) -> None:
    if how in ("failed", "drift", "applied", "unknown", "applied_unverified"):
        assert server.send(subject, outcome=how) is None
    elif how in ("declined", "cancelled", "timed_out"):
        server.record(how, subject)
    else:
        server.record("refused", subject, reason=Reason(how))


@pytest.mark.parametrize(
    "story",
    [
        ["failed", "failed", "failed"],
        ["drift", "failed", "drift"],
        ["after_token", "too_fast", "bad_answer"],
        ["declined", "declined", "declined"],
        ["cancelled", "timed_out", "cancelled"],
        ["cancelled", "cancelled", "prompt_fatigue"],
    ],
)
def test_a_tool_is_paused_for_an_hour(tmp_path: Path, story: list[str]) -> None:
    server = Server(tmp_path)
    for how in story[:-1]:
        fail(server, how)
    assert server.refused_by() is None
    fail(server, story[-1])
    found = server.limits.confirm(SUBJECT)
    assert found is not None
    assert found.limit is Limit.BREAKER
    assert found.ends_in == pytest.approx(3600)
    # Every token, every instance, that tool alone.
    elsewhere = other(token_id="t_other", instance="second", identity="id-9")
    assert server.limits.confirm(elsewhere) == Refusal(Limit.BREAKER, None)
    assert server.refused_by(other(tool="another")) is None
    before = len(server.rig.requests)
    assert limit(server.send()) is Limit.BREAKER
    assert len(server.rig.requests) == before
    restarted = Limits(
        server.rig.db,
        settings=lambda: server.settings,
        wall=server.rig.wall,
        monotonic=server.rig.mono,
    )
    assert limit(restarted.confirm(SUBJECT)) is Limit.BREAKER
    server.tick(3599)
    assert server.refused_by() is Limit.BREAKER
    server.tick(1)
    assert server.refused_by() is None


@pytest.mark.parametrize(
    "how", ["applied", "unknown", "applied_unverified", "elicit_error", "no_form", "limit", "gate"]
)
def test_what_is_no_failure_pauses_nothing(tmp_path: Path, how: str) -> None:
    server = Server(tmp_path)
    for _ in range(4):
        fail(server, how)
    assert server.refused_by() is None


def test_failures_more_than_an_hour_apart_pause_nothing(tmp_path: Path) -> None:
    server = Server(tmp_path)
    fail(server, "failed")
    server.tick(1801)
    fail(server, "failed")
    server.tick(1800)
    fail(server, "failed")
    assert server.refused_by() is None


def test_a_longer_pause_holds_after_the_failures_are_an_hour_old(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(pause_minutes=MAX_MINUTES))
    for _ in range(3):
        fail(server, "failed")
    server.tick(86399)
    assert server.refused_by() is Limit.BREAKER
    server.tick(1)
    assert server.refused_by() is None


@pytest.mark.parametrize("tokens", [("t_one",) * 3, ("t_one", "t_other", "t_third")])
def test_two_noes_leave_other_series_alone_and_a_third_pauses_the_tool(
    tmp_path: Path, tokens: tuple[str, str, str]
) -> None:
    server = Server(tmp_path, LimitSettings())
    elsewhere = other(token_id=tokens[0], identity="id-9")
    for number, token in enumerate(tokens[:2]):
        server.record("declined", other(token_id=token, identity=f"id-{number}"))
        # The series that got the no has its own wait.
        assert server.refused_by(other(token_id=token, identity=f"id-{number}")) is Limit.COOLDOWN
    assert server.refused_by(elsewhere) is None
    server.record("declined", other(token_id=tokens[2], identity="id-2"))
    found = server.limits.confirm(elsewhere)
    assert found is not None
    assert found.limit is Limit.BREAKER
    # Another token's noes give a caller no time to read.
    assert (found.ends_in is None) is (len(set(tokens)) > 1)


def test_a_row_whose_tool_cannot_be_read_counts_for_every_tool(tmp_path: Path) -> None:
    server = Server(tmp_path)
    server.record("declined", tool=None)
    server.record("declined", tool=None)
    server.record("declined", tool=None)
    assert server.refused_by(other(tool="another")) is Limit.BREAKER


def test_the_pause_for_a_tool_can_be_switched_off(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(pause_minutes=None))
    for _ in range(3):
        fail(server, "failed")
    assert server.refused_by() is None


def unknown_change(server: Server) -> str:
    """A change sent whose end is not known."""
    attempt = new_attempt()
    assert server.send(other(attempt=attempt), outcome="unknown") is None
    return attempt


@pytest.mark.parametrize("late", ["failed", "drift"])
def test_a_failure_learned_late_pauses_the_tool(tmp_path: Path, late: str) -> None:
    server = Server(tmp_path)
    attempts = [unknown_change(server) for _ in range(3)]
    server.tick(2 * 3600)
    assert server.refused_by() is None
    for attempt in attempts:
        server.rig.journal.settle(attempt, late)
    found = server.limits.confirm(SUBJECT)
    assert found is not None
    assert found.limit is Limit.BREAKER
    assert found.ends_in == pytest.approx(3600)


@pytest.mark.parametrize("late", ["applied", "applied_unverified"])
def test_a_late_success_is_no_failure_and_no_second_change(tmp_path: Path, late: str) -> None:
    server = Server(tmp_path, settings(caps=caps(4)))
    for attempt in [unknown_change(server) for _ in range(3)]:
        server.rig.journal.settle(attempt, late)
    assert server.rig.events().count("reconciled") == 3
    assert server.send() is None
    assert limit(server.send()) is Limit.HOURLY


def test_an_attempt_is_one_failure_however_many_rows_say_it(tmp_path: Path) -> None:
    server = Server(tmp_path)
    attempt = new_attempt()
    assert server.send(other(attempt=attempt), outcome="failed") is None
    for _ in range(3):
        server.record("refused", other(attempt=attempt), Reason.AFTER_TOKEN)
    assert server.refused_by() is None


def test_a_row_added_under_a_failed_attempt_ends_no_pause(tmp_path: Path) -> None:
    server = Server(tmp_path)
    first = new_attempt()
    assert server.send(other(attempt=first), outcome="failed") is None
    assert server.send(outcome="failed") is None
    server.tick(59 * 60)
    assert server.send(outcome="failed") is None
    server.tick(2 * 60)
    assert server.refused_by() is Limit.BREAKER
    server.record("refused", other(attempt=first), Reason.AFTER_TOKEN)
    found = server.limits.confirm(SUBJECT)
    assert found is not None
    assert found.limit is Limit.BREAKER
    assert found.ends_in == pytest.approx(58 * 60)


def test_a_row_added_after_a_clock_set_back_does_not_age_a_failure(tmp_path: Path) -> None:
    server = Server(tmp_path)
    first = new_attempt()
    server.record("refused", other(attempt=first), Reason.AFTER_TOKEN)
    server.record("refused", reason=Reason.AFTER_TOKEN)
    server.record("refused", reason=Reason.AFTER_TOKEN)
    server.step_wall(-7200)
    server.record("refused", other(attempt=first), Reason.AFTER_TOKEN)
    server.tick(3700)
    assert server.refused_by() is Limit.BREAKER


@pytest.mark.parametrize("seed", range(12))
def test_extra_rows_on_failed_attempts_never_open_a_tool_earlier(tmp_path: Path, seed: int) -> None:
    """The same failures on two servers, one of which also records more about them, later."""
    chance = random.Random(seed)  # noqa: S311 - a repeatable story, not a secret
    # Three failures inside an hour, so that the pause hangs on the time of each one.
    failures = {new_attempt(): minute for minute in (0, chance.randrange(30), 59)}
    extras: list[tuple[int, str, str, Reason | None]] = []
    for attempt in failures:
        for _ in range(chance.randrange(1, 4)):
            event, reason = chance.choice(
                (
                    ("refused", Reason.AFTER_TOKEN),
                    ("refused", Reason.TOO_FAST),
                    ("refused", Reason.PROMPT_FATIGUE),
                    ("declined", None),
                    ("cancelled", None),
                )
            )
            extras.append((chance.randrange(61, 190), attempt, event, reason))
    chance.shuffle(extras)
    plain, noisy = (tmp_path / "plain", tmp_path / "noisy")
    plain.mkdir()
    noisy.mkdir()
    servers = Server(plain), Server(noisy)
    refused = 0
    for minute in range(190):
        for attempt, when in failures.items():
            if when == minute:
                for server in servers:
                    server.record("refused", other(attempt=attempt), Reason.AFTER_TOKEN)
        for when, attempt, event, reason in extras:
            if when == minute:
                servers[1].record(event, other(attempt=attempt), reason)
        without, with_more = (server.refused_by() for server in servers)
        if without is not None:
            refused += 1
            assert with_more is not None, f"open at minute {minute}"
        for server in servers:
            server.tick(60)
    assert refused, "the story never paused the tool, so it showed nothing"


def test_a_late_failure_ends_no_pause(tmp_path: Path) -> None:
    server = Server(tmp_path)
    unknown = unknown_change(server)
    for _ in range(3):
        assert server.send(outcome="failed") is None
    server.tick(30 * 60)
    server.rig.journal.settle(unknown, "failed")
    found = server.limits.confirm(SUBJECT)
    assert found is not None
    assert found.limit is Limit.BREAKER
    assert found.ends_in is not None
    assert found.ends_in >= 30 * 60


@pytest.mark.parametrize("stored", ["network", None, "[withheld]"])
def test_a_class_this_version_does_not_know_counts_for_every_class(
    tmp_path: Path, stored: str | None
) -> None:
    server = Server(tmp_path, LimitSettings(caps=caps(1), cooldown_minutes=None))
    server.rig.journal.append_sending(
        new_attempt(), entry(SUBJECT, action_class=stored), server.rig.lease
    )
    assert server.refused_by() is Limit.HOURLY
    server.settings = LimitSettings()
    assert server.refused_by() is Limit.COOLDOWN


def test_a_confirmed_change_that_was_not_recorded_gives_its_place_back(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = Server(tmp_path, settings(caps=caps(1)))
    subject = other(attempt=new_attempt())
    assert server.limits.prompt(subject) is None
    server.record("asked", subject)

    def fails(*args: object) -> None:
        raise sqlite3.OperationalError("fake: disk is full")

    check = server.limits.check(subject)
    with monkeypatch.context() as patched:
        patched.setattr(server.rig.journal, "_insert", fails)
        with pytest.raises(Refused):
            server.rig.journal.append_sending(
                subject.attempt, entry(subject), server.rig.lease, check=check
            )
    assert server.refused_by() is Limit.HOURLY
    check.release()
    assert server.refused_by() is None


def test_removing_the_row_last_read_and_later_ones_is_not_going_back(tmp_path: Path) -> None:
    server = Server(tmp_path)
    assert server.send(outcome="applied") is None
    server.limits.observe()
    server.record("refused", reason=Reason.GATE)
    server.record("refused", reason=Reason.GATE)
    server.tick(31 * 86400)
    server.record("refused", reason=Reason.GATE)
    assert server.rig.journal.prune(days=30, allow_large=True).removed == 4
    assert server.refused_by() is None
    assert server.refused_by() is None


def test_rows_added_to_an_attempt_are_not_a_journal_that_went_back(tmp_path: Path) -> None:
    server = Server(tmp_path)
    attempt = unknown_change(server)
    server.limits.observe()
    server.rig.journal.mark_reviewed(attempt)
    server.limits.observe()
    server.rig.journal.settle(attempt, "failed")
    assert server.refused_by() is None


# --- after a restored backup ---------------------------------------------------------------------


def restored(server: Server) -> None:
    server.record("refused", reason=Reason.GATE)
    (server.rig.data_dir / HEAD_FILE).unlink()
    server.rig.journal.acknowledge_restore("owner")


def test_a_restored_backup_starts_every_limit_full(tmp_path: Path) -> None:
    server = Server(tmp_path, LimitSettings())
    restored(server)
    fresh = other(tool="another", identity="id-2", attempt=new_attempt())
    for found in (
        server.limits.preview(fresh),
        server.limits.confirm(fresh),
        server.limits.prompt(fresh),
        server.send(fresh),
    ):
        assert found is not None
        assert found.limit is Limit.RESTORED
    assert server.rig.requests == []
    server.tick(3599)
    assert server.refused_by(fresh) is Limit.RESTORED
    server.tick(1)
    assert server.send(fresh) is None


def test_every_cap_is_full_for_one_hour_after_a_restore_and_then_counts_anew(
    tmp_path: Path,
) -> None:
    server = Server(tmp_path, settings(caps=caps(None, 2)))
    assert server.send() is None
    assert server.send() is None
    assert limit(server.send()) is Limit.DAILY
    restored(server)
    server.tick(59 * 60)
    found = server.send()
    assert found is not None
    assert found.limit is Limit.RESTORED
    assert found.ends_in == pytest.approx(60)
    server.tick(2 * 60)
    # The two from before the acknowledgement count no more, the two after it do.
    assert server.send() is None
    assert server.send() is None
    assert limit(server.send()) is Limit.DAILY
    assert len(server.rig.requests) == 4


@pytest.mark.parametrize(
    ("chosen", "seconds"),
    [
        (LimitSettings(caps=caps(5, None), cooldown_minutes=None, pause_minutes=None), 3600),
        (LimitSettings(caps=caps(None, None), pause_minutes=None), 600),
        (LimitSettings(caps=caps(None, None), cooldown_minutes=None, pause_minutes=30), 1800),
    ],
)
def test_each_limit_is_full_for_its_own_time_after_a_restore(
    tmp_path: Path, chosen: LimitSettings, seconds: int
) -> None:
    server = Server(tmp_path, chosen)
    restored(server)
    found = server.limits.confirm(SUBJECT)
    assert found is not None
    assert found.limit is Limit.RESTORED
    assert found.ends_in == pytest.approx(seconds)
    server.tick(seconds)
    assert server.refused_by() is None


def test_the_prompt_budget_is_full_for_an_hour_after_a_restore(tmp_path: Path) -> None:
    chosen = LimitSettings(caps=caps(None, None), cooldown_minutes=None, pause_minutes=None)
    server = Server(tmp_path, chosen)
    restored(server)
    assert limit(server.limits.prompt(asking())) is Limit.RESTORED
    server.tick(3600)
    assert server.limits.prompt(asking()) is None


# --- disk, bulk and reading ----------------------------------------------------------------------


def test_nothing_starts_on_a_full_disk(tmp_path: Path) -> None:
    server = Server(tmp_path)
    server.rig.free = MIN_FREE_BYTES - 1
    assert limit(server.limits.preview(SUBJECT)) is Limit.DISK
    assert server.refused_by() is Limit.DISK
    [said] = [item.message for item in server.rig.health.messages() if item.key == HEALTH_DISK]
    # The journal's own words for the same thing.
    server.rig.health.clear(HEALTH_DISK)
    server.rig.journal.check()
    assert [m.message for m in server.rig.health.messages() if m.key == HEALTH_DISK] == [said]
    server.rig.free = 10 * 1024**3
    assert server.refused_by() is None
    assert not any(item.key == HEALTH_DISK for item in server.rig.health.messages())


def test_free_space_that_cannot_be_read_refuses(tmp_path: Path) -> None:
    def broken(path: Path) -> int:
        raise OSError

    server = Server(tmp_path)
    limits = Limits(server.rig.db, disk_free=broken)
    assert limit(limits.confirm(SUBJECT)) is Limit.DISK


def test_a_tool_name_holding_a_mask_marker_counts_for_every_tool(tmp_path: Path) -> None:
    server = Server(tmp_path)
    server.record("declined", tool="fake_secret-name")
    server.record("declined", tool="fake_secret-name")
    server.record("declined", tool="fake_secret-name")
    assert server.rig.journal.rows()[-1]["tool"] == "fake_[REDACTED]"
    assert server.refused_by(other(tool="another")) is Limit.BREAKER


def test_a_row_whose_token_cannot_be_read_counts_as_a_prompt_for_every_token(
    tmp_path: Path,
) -> None:
    for token in (None, "not a word"):
        directory = tmp_path / str(token)
        directory.mkdir()
        server = Server(directory, settings(prompt_per_hour=1, pause_minutes=None))
        server.record("asked", token_id=token)
        assert limit(server.limits.prompt(other(token_id="t_other", attempt=new_attempt()))) is (
            Limit.PROMPTS
        )


def test_prompts_an_hour_old_count_no_more_while_their_rows_are_kept(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(pause_minutes=None))
    for _ in range(6):
        server.record("asked")
    assert limit(server.limits.prompt(asking())) is Limit.PROMPTS
    server.tick(3600)
    assert server.limits.prompt(asking()) is None


def test_a_clock_set_back_holds_a_cap_past_its_hour(tmp_path: Path) -> None:
    """An hour has passed for the server, but the row is from the future by the wall clock, so
    it is as young as it can be: of its two ages the younger counts, which opens nothing."""
    server = Server(tmp_path, settings(caps=caps(1)))
    assert server.send() is None
    server.step_wall(-7200)
    server.tick(3600)
    assert server.refused_by() is Limit.HOURLY


def test_a_row_from_the_future_counts_as_made_now_and_no_later(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(caps=caps(1)))
    assert server.send() is None
    server.step_wall(-7200)
    fresh = Limits(
        server.rig.db,
        settings=lambda: server.settings,
        wall=server.rig.wall,
        monotonic=server.rig.mono,
    )
    found = fresh.confirm(SUBJECT)
    assert found is not None
    assert found.ends_in == pytest.approx(3600)


def test_a_place_not_read_back_counts_as_made_now_and_no_later(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(caps=caps(1)))
    check = server.limits.check(other(attempt=new_attempt()))
    with server.rig.db.transaction() as conn:
        assert check(conn) is None
    server.step_wall(-7200)
    found = server.limits.confirm(SUBJECT)
    assert found is not None
    assert found.ends_in == pytest.approx(3600)


def test_a_pause_of_a_day_holds_for_a_day_after_the_last_failure(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(pause_minutes=MAX_MINUTES))
    fail(server, "failed")
    server.tick(30 * 60)
    fail(server, "failed")
    server.tick(29 * 60)
    fail(server, "failed")
    server.tick(24 * 3600 + 30 * 60 - 59 * 60)
    assert server.refused_by() is Limit.BREAKER
    fresh = Limits(
        server.rig.db,
        settings=lambda: server.settings,
        wall=server.rig.wall,
        monotonic=server.rig.mono,
    )
    assert limit(fresh.confirm(SUBJECT)) is Limit.BREAKER


# --- a journal that went back -------------------------------------------------------------------


def snapshot(server: Server) -> tuple[sqlite3.Connection, bytes]:
    """The database and the head file as they are now."""
    copy = sqlite3.connect(":memory:")
    with contextlib.closing(sqlite3.connect(server.rig.db.path)) as conn:
        conn.backup(copy)
    return copy, (server.rig.data_dir / HEAD_FILE).read_bytes()


def put_back(server: Server, taken: tuple[sqlite3.Connection, bytes], *, head: bool) -> None:
    with contextlib.closing(sqlite3.connect(server.rig.db.path)) as conn:
        taken[0].backup(conn)
    if head:
        (server.rig.data_dir / HEAD_FILE).write_bytes(taken[1])


def left(server: Server) -> int:
    """How many changes are allowed now."""
    return next(count for count in range(100) if server.send() is not None)


def test_what_was_sent_before_a_restore_counts_no_more_after_its_hour(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(caps=caps(None, 3)))
    assert server.send() is None
    early = snapshot(server)
    assert server.send() is None
    assert server.send() is None
    server.limits.observe()
    put_back(server, early, head=False)
    server.rig.journal.acknowledge_restore("owner")
    assert server.refused_by() is Limit.RESTORED
    server.tick(61 * 60)
    assert left(server) == 3


def test_a_place_taken_before_a_restore_is_dropped_with_the_rest(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(caps=caps(None, 1)))
    check = server.limits.check(other(attempt=new_attempt()))
    with server.rig.db.transaction() as conn:
        assert check(conn) is None
    restored(server)
    server.limits.observe()
    server.tick(61 * 60)
    assert left(server) == 1


def test_only_an_acknowledgement_just_read_sets_older_rows_aside(tmp_path: Path) -> None:
    """With the clock a day ahead the acknowledgement is not read, and the rows count again."""
    server = Server(tmp_path, settings(caps=caps(None, 2)))
    assert server.send() is None
    assert server.send() is None
    restored(server)
    server.limits.observe()
    server.step_wall(26 * 3600)
    server.tick(3600)
    assert server.refused_by() is Limit.DAILY


def test_a_second_restore_to_an_older_copy_still_counts(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(caps=caps(None, 2), pause_minutes=None))
    server.record("refused", reason=Reason.GATE)
    early = snapshot(server)
    for _ in range(20):
        server.record("refused", reason=Reason.GATE)
    restored(server)
    server.limits.observe()
    put_back(server, early, head=False)
    server.rig.journal.acknowledge_restore("owner")
    server.tick(61 * 60)
    assert left(server) == 2


def test_a_journal_that_went_back_with_no_acknowledgement_refuses(tmp_path: Path) -> None:
    """The head goes back with the database, so the journal itself finds nothing wrong."""
    server = Server(tmp_path, settings(caps=caps(None, 5)))
    assert server.send() is None
    early = snapshot(server)
    assert server.send() is None
    server.limits.observe()
    put_back(server, early, head=True)
    assert server.rig.journal.check().problem is None
    found = server.limits.confirm(SUBJECT)
    assert found == Refusal(Limit.REWOUND)
    assert found.tell_owner
    assert limit(server.send()) is Limit.REWOUND
    assert limit(server.limits.preview(SUBJECT)) is Limit.REWOUND
    # Nor once the restored journal has grown past what was read.
    for _ in range(10):
        server.record("refused", reason=Reason.GATE)
    assert server.refused_by() is Limit.REWOUND
    assert len(server.rig.requests) == 2


@pytest.mark.parametrize("column", ["mac", "attempt"])
def test_a_known_row_that_is_now_another_refuses(tmp_path: Path, column: str) -> None:
    server = Server(tmp_path)
    server.record("declined")
    server.record("refused", reason=Reason.GATE)
    server.limits.observe()
    # The newest row's seal, or an older row's attempt.
    row = 2 if column == "mac" else 1
    with hand_edit(server.rig.data_dir) as conn:
        conn.execute(f"UPDATE journal SET {column} = ? WHERE id = ?", ("0" * 32, row))  # noqa: S608
    assert server.refused_by() is Limit.REWOUND


def test_rows_removed_with_age_are_not_a_journal_that_went_back(tmp_path: Path) -> None:
    server = Server(tmp_path)
    assert server.send(outcome="applied") is None
    server.limits.observe()
    server.tick(31 * 86400)
    server.record("refused", reason=Reason.GATE)
    assert server.rig.journal.prune(days=30, allow_large=True).removed == 2
    assert server.refused_by() is None


# --- reading, and giving a place back ------------------------------------------------------------


def test_asking_does_not_wait_for_a_writer(tmp_path: Path) -> None:
    server = Server(tmp_path)
    with server.rig.db.transaction():
        start = time.monotonic()
        assert server.limits.preview(SUBJECT) is None
        assert server.limits.confirm(SUBJECT) is None
        assert server.limits.prompt(asking()) is None
        server.limits.observe()
        assert time.monotonic() - start < 2


def test_a_place_is_given_back_when_nothing_was_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    server = Server(tmp_path, settings(caps=caps(1)))

    def fails(*args: object) -> None:
        raise sqlite3.OperationalError("fake: disk is full")

    subject = other(attempt=new_attempt())
    check = server.limits.check(subject)
    monkeypatch.setattr(server.rig.journal, "_insert", fails)
    with pytest.raises(Refused):
        server.rig.journal.append_sending(
            subject.attempt, entry(subject), server.rig.lease, check=check
        )
    monkeypatch.undo()
    assert server.refused_by() is Limit.HOURLY
    check.release()
    assert server.refused_by() is None


def test_a_place_whose_change_is_recorded_is_not_given_back(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(caps=caps(1)))
    subject = other(attempt=new_attempt())
    check = server.limits.check(subject)
    server.rig.journal.append_sending(
        subject.attempt, entry(subject), server.rig.lease, check=check
    )
    server.step_wall(10 * 86400)
    check.release()
    assert server.refused_by() is Limit.HOURLY


def test_a_database_that_cannot_be_read_refuses(tmp_path: Path) -> None:
    server = Server(tmp_path)
    server.rig.db.path.write_bytes(b"not a database" * 100)
    found = server.limits.confirm(SUBJECT)
    assert found == Refusal(Limit.UNREADABLE)
    assert found.tell_owner
    assert "journal could not be read" in found.message
    assert limit(server.limits.preview(SUBJECT)) is Limit.UNREADABLE
    check = server.limits.check(other(attempt=new_attempt()))
    with contextlib.closing(sqlite3.connect(":memory:")) as conn:
        assert check(conn) is not None
    assert check.refusal == Refusal(Limit.UNREADABLE)


@pytest.mark.parametrize(("items", "allowed"), [(0, False), (1, True), (25, True), (26, False)])
def test_one_call_names_at_most_25_items(tmp_path: Path, items: int, allowed: bool) -> None:
    assert (Server(tmp_path).limits.bulk(items) is None) is allowed


# --- settings ------------------------------------------------------------------------------------


def test_settings_that_fail_allow_nothing(tmp_path: Path) -> None:
    server = Server(tmp_path)

    def broken() -> LimitSettings:
        raise RuntimeError("fake")

    for chosen in (broken, lambda: None):
        limits = Limits(server.rig.db, settings=chosen)  # type: ignore[arg-type]
        for found, expected in (
            (limits.preview(SUBJECT), Limit.DAILY),
            (limits.bulk(1), Limit.BULK),
        ):
            assert found is not None
            assert found.limit is expected
            assert found.tell_owner
            assert "Some limit settings cannot be read." in found.message


def test_a_limit_that_is_only_reached_asks_nothing_of_the_owner(tmp_path: Path) -> None:
    found = Server(tmp_path, settings(caps=caps(0))).limits.confirm(SUBJECT)
    assert found is not None
    assert not found.tell_owner
    assert "settings" not in found.message


def test_a_section_is_read_with_defaults_for_what_is_absent() -> None:
    assert LimitSettings.read(None) == LimitSettings()
    assert LimitSettings.read({}) == LimitSettings()
    found = LimitSettings.read(
        {
            "local": {"per_hour": 5},
            "destructive": {"per_hour": "off", "per_day": False},
            "cooldown_minutes": "off",
            "pause_minutes": 5,
            "bulk_max": 2,
            "preview_per_hour": 7,
            "prompt_per_hour": False,
            "elicit_seconds": 90,
            "min_person_ms": 1500,
            "preview_minutes": 5,
        }
    )
    assert found.caps[ActionClass.LOCAL] == Caps(5, 300)
    assert found.caps[ActionClass.DESTRUCTIVE] == Caps(None, None)
    assert found.caps[ActionClass.INDEXER] == Caps(20, 100)
    assert (found.cooldown_minutes, found.pause_minutes, found.bulk_max) == (None, 5, 2)
    assert (found.preview_per_hour, found.prompt_per_hour, found.problems) == (7, None, ())


STRICTEST = {
    "preview_per_hour": 0,
    "prompt_per_hour": 0,
    "cooldown_minutes": MAX_MINUTES,
    "pause_minutes": MAX_MINUTES,
    "bulk_max": 0,
}


@pytest.mark.parametrize("bad", [None, True, "10", 1.5, -1, 10**9, [], math.nan])
@pytest.mark.parametrize("key", list(STRICTEST))
def test_a_value_that_cannot_be_read_is_the_strictest(key: str, bad: object) -> None:
    found = LimitSettings.read({key: bad})
    assert getattr(found, key) == STRICTEST[key]
    assert found.problems


def test_the_item_cap_cannot_be_switched_off_or_raised() -> None:
    for bad in (False, "off", 26, 0):
        assert LimitSettings.read({"bulk_max": bad}).bulk_max == 0


@pytest.mark.parametrize(
    "block",
    [None, False, "off", 5, {"per_huor": 1}, {"per_hour": None}, {"per_hour": -1}],
)
def test_a_class_that_cannot_be_read_allows_nothing(block: object) -> None:
    found = LimitSettings.read({"local": block})
    assert found.caps[ActionClass.LOCAL].per_hour == 0
    assert found.caps[ActionClass.EXTERNAL] == Caps(20, 100)
    assert found.problems


@pytest.mark.parametrize("raw", [5, "off", [1], False])
def test_a_section_that_is_no_mapping_allows_nothing(raw: object) -> None:
    found = LimitSettings.read(raw)
    assert all(found.caps[cls] == Caps(0, 0) for cls in ActionClass)
    assert {name: getattr(found, name) for name in STRICTEST} == STRICTEST


def test_an_unknown_key_is_named_as_a_problem_and_widens_nothing() -> None:
    found = LimitSettings.read({"a_secret_key": 1})
    assert dataclasses.replace(found, problems=()) == LimitSettings()
    assert found.problems == ("limits: an unknown key is ignored",)


def test_values_given_directly_are_held_to_the_same_bounds() -> None:
    found = LimitSettings(
        caps={ActionClass.LOCAL: Caps(-1, "9")},  # type: ignore[arg-type]
        preview_per_hour=True,
        cooldown_minutes=0,
        bulk_max=None,  # type: ignore[arg-type]
    )
    assert found.caps[ActionClass.LOCAL] == Caps(0, 0)
    assert found.caps[ActionClass.EXTERNAL] == Caps(0, 0)
    assert (found.preview_per_hour, found.cooldown_minutes, found.bulk_max) == (0, MAX_MINUTES, 0)


@pytest.mark.parametrize("found", [Refusal(one, 90.0) for one in Limit if one is not Limit.APART])
def test_a_message_names_the_limit_and_when_it_ends(found: Refusal) -> None:
    assert found.limit.value in found.message
    assert found.message.endswith("It ends in about 2 minutes.")


def test_the_wait_after_the_same_thing_says_the_actions_words() -> None:
    found = Refusal(Limit.APART, 240.0, words="Just now.")
    assert found.message == "Just now. Ask again in about 4 minutes. Nothing was sent."
    assert Refusal(Limit.APART, 0.5, words="Just now.").message.startswith(
        "Just now. Ask again in about 1 minute. "
    )


def test_how_long_the_pause_after_a_restore_lasts(tmp_path: Path) -> None:
    server = Server(tmp_path, LimitSettings())
    local = {ActionClass.LOCAL}
    assert server.limits.restore_left(local, person=False) is None
    restored(server)
    assert server.limits.restore_left(set(), person=False) is None
    assert server.limits.restore_left(local, person=False) == pytest.approx(3600)
    server.tick(3599)
    assert server.limits.restore_left(local, person=False) == pytest.approx(1)
    server.tick(1)
    assert server.limits.restore_left(local, person=False) is None


@pytest.mark.parametrize(
    ("changed", "seconds"),
    [
        ({"pause_minutes": 90}, 5400),
        ({"cooldown_minutes": 120}, 7200),
        ({"caps": caps(None), "pause_minutes": 5, "cooldown_minutes": None}, 300),
        ({"caps": caps(None), "pause_minutes": None, "cooldown_minutes": None}, None),
    ],
)
def test_the_pause_is_the_longest_that_is_switched_on(
    tmp_path: Path, changed: dict[str, object], seconds: int | None
) -> None:
    server = Server(tmp_path, settings(**changed))
    restored(server)
    found = server.limits.restore_left({ActionClass.LOCAL}, person=False)
    assert found == (None if seconds is None else pytest.approx(seconds))


@pytest.mark.parametrize("person", [True, False])
@pytest.mark.parametrize(
    "chosen",
    [
        LimitSettings(),
        LimitSettings(caps=caps(None), pause_minutes=None, cooldown_minutes=None),
        LimitSettings(caps=caps(None), pause_minutes=None, cooldown_minutes=10),
        LimitSettings(caps=caps(None), pause_minutes=90, cooldown_minutes=None),
        LimitSettings(cooldown_minutes=120),
        LimitSettings(caps=caps(None, 5), prompt_per_hour=None),
        LimitSettings(caps=caps(None), prompt_per_hour=0, pause_minutes=None),
        LimitSettings(
            caps=caps(None), prompt_per_hour=None, pause_minutes=None, cooldown_minutes=None
        ),
    ],
)
def test_the_note_of_a_restore_ends_with_its_last_refusal(
    tmp_path: Path, chosen: LimitSettings, person: bool
) -> None:
    server = Server(tmp_path, chosen)
    restored(server)
    left = server.limits.restore_left({SUBJECT.action_class}, person=person)

    def refusing() -> bool:
        """Whether anything a call goes through still refuses for the restore."""
        fresh = other(tool="another", identity="id-2", attempt=new_attempt())
        found = [server.limits.preview(fresh), server.limits.confirm(fresh)]
        if person:
            found.append(server.limits.prompt(dataclasses.replace(fresh, attempt=new_attempt())))
        # Last: a change that is allowed here is recorded, and counts for what comes after it.
        found.append(server.send(fresh))
        return any(f is not None and f.limit is Limit.RESTORED for f in found)

    if left is None:
        assert not refusing()
        return
    server.tick(left - 1)
    assert refusing()
    server.tick(2)
    assert not refusing()


# --- what is held of several that were refused ----------------------------------------------------


def refused_together(server: Server, subject: Subject, *items: str) -> None:
    """A call without a question for ``items`` that was refused for none of them in particular."""
    mark = server.limits.together(dataclasses.replace(subject, asked=items))
    server.limits.together_over(mark, held=True)


def held(server: Server, subject: Subject, item: str) -> bool:
    """Whether ``item`` by itself waits where it would be sent without a question."""
    one = dataclasses.replace(subject, identity=item, asked=(item,), unasked=True)
    found = server.limits.confirm(one)
    assert limit(found) in (None, Limit.COOLDOWN)
    return found is not None


@pytest.mark.parametrize(
    "second",
    [other(token_id="t_other"), other(action_class=ActionClass.EXTERNAL)],
    ids=["another token", "another class"],
)
def test_the_cap_on_what_is_held_is_by_token_and_by_class(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, second: Subject
) -> None:
    monkeypatch.setattr(limits_module, "HELD_MOST", 3)
    server = Server(tmp_path, settings(cooldown_minutes=10))
    refused_together(server, SUBJECT, "a", "b", "c", "d")
    assert held(server, SUBJECT, "e")
    assert not held(server, second, "e")
    refused_together(server, second, "f", "g")
    assert held(server, second, "f")
    assert held(server, second, "g")
    assert not held(server, second, "h")


def test_a_hold_older_than_the_wait_is_dropped_and_can_be_made_again(tmp_path: Path) -> None:
    server = Server(tmp_path, settings(cooldown_minutes=10))
    refused_together(server, SUBJECT, "a", "b")
    server.tick(601)
    assert not held(server, SUBJECT, "a")
    refused_together(server, SUBJECT, "a", "b")
    assert held(server, SUBJECT, "a")
