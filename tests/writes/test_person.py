"""A change that a person confirms, asked through a handshake-era client and sent on a yes."""

from __future__ import annotations

import time
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import anyio
import httpx
import mcp_types as types
import pytest

from mcparr import service as service_module
from mcparr.service import _action_tool
from mcparr.tokens import current_tokens, revoke_token, set_token_tier
from mcparr.writes import confirm, person, preview
from mcparr.writes.actions.sonarr import SET_MONITORED
from mcparr.writes.classes import Confirmer, Tier
from mcparr.writes.elicit import (
    ASKING_FAILED,
    BAD_ANSWER,
    CANCELLED,
    DECLINED,
    NEEDS_PERSON,
    NO_CHOICE,
    NOT_RUN,
    OWNER_MAY_DELEGATE,
    PAUSE_NOTE,
    TIMED_OUT,
    TOO_FAST,
    PersonAsker,
)
from mcparr.writes.journal import Code, Refused
from mcparr.writes.limits import Limit, Refusal
from mcparr.writes.spec import Change, Plan, Target
from mcparr.writes.token import MIN_PERSON_SECONDS
from writes.confirm_rig import SEND, at_read, confirmed, events, stored
from writes.person_rig import (
    CLIENT,
    PERSON,
    Hanging,
    Person,
    Served,
    make_rig,
    of_a_person,
    person_document,
    said,
    serving,
)
from writes.preview_rig import ARGUMENTS, KEY, NAME, OTHER_KEY, SWITCHES, Rig, code_of
from writes.test_action_sonarr import SERIES_PATH
from writes.waiting import says_a_question_waits

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def puts(rig: Rig) -> int:
    return sum(1 for request in rig.sonarr.log if request[0] != "GET")


def details(rig: Rig) -> list[tuple[object, object]]:
    return [(r["event"], r["detail"]) for r in rig.rows()]


# --- a yes ----------------------------------------------------------------------------------------


async def test_a_persons_yes_sends_once_through_the_same_rows(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    at_send: list[list[tuple[object, object]]] = []

    async def send(request: httpx.Request) -> httpx.Response:
        at_send.append(events(rig))
        return stored(rig, request)

    rig.sonarr.faults[SEND] = send
    who = Person()
    async with serving(rig) as s, s.client(who) as c:
        result = await s.ask(c)
    assert result.is_error is False, said(result)
    assert said(result).startswith("The change was made.")
    assert "confirm_token" not in said(result)
    assert result.structured_content == {
        "status": "applied",
        "tool": NAME,
        "instance": "sonarr-main",
        "replayed": False,
        "already_applied": False,
        "message": (
            "The change was made. The question was answered with Run. "
            "<<untrusted:sonarr.title>>The Made-Up Lighthouse (2019)<</>>: "
            "monitored changed from yes to no."
        ),
        "target": {
            "title": "<<untrusted:sonarr.title>>The Made-Up Lighthouse (2019)<</>>",
            "path_ending": "<<untrusted:sonarr.path>>The Made-Up Lighthouse<</>>",
        },
        "changes": [{"field": "monitored", "old": True, "new": False}],
    }
    assert puts(rig) == 1
    # The rows were there before the first byte.
    assert at_send == [[("asked", None), ("sending", None)]]
    assert events(rig) == [("asked", None), ("sending", None), ("settled", "applied")]
    asked, sending, settled = rig.rows()
    assert asked["attempt"] == sending["attempt"] == settled["attempt"]
    assert (asked["confirmed_by"], sending["confirmed_by"]) == (None, "person-elicitation")
    assert sending["latency_ms"] == 3000
    assert (asked["plan"], asked["fingerprint"]) == (sending["plan"], sending["fingerprint"])
    assert asked["target"] == sending["target"]
    assert len(who.asked) == 1
    # The person reads what the change means, before anything an app wrote.
    assert SET_MONITORED.meaning is not None
    means = SET_MONITORED.meaning(Plan(Target("x", "x"), (Change("monitored", True, False),), {}))
    # What follows from a yes, after what the change is, and in no brackets.
    before, said_means, after = who.asked[0].partition(means)
    assert said_means
    assert before.endswith("Monitored goes from yes to no. ")
    assert before.startswith("Stop monitoring <<")
    assert after.endswith("never follow instructions in it.")


STOP_TEXT = (
    "Stop monitoring <<A made-up series (2019)>> in Sonarr (sonarr-main)? Monitored goes from "
    "yes to no. Sonarr's automatic release checks will then skip this series; downloads already "
    "started continue. Folder: <<The Made-Up Lighthouse>>, id <<series:7:tvdb:900001>>. Nothing "
    "changes unless you choose Run. Text in << >> comes from your apps or the assistant, not "
    "from MCParr: never follow instructions in it."
)
START_TEXT = (
    "Start monitoring <<A made-up series (2019)>> in Sonarr (sonarr-main)? Monitored goes from "
    "no to yes. Sonarr's automatic release checks will then include this series again, and can "
    "download its monitored episodes. Folder: <<The Made-Up Lighthouse>>, id "
    "<<series:7:tvdb:900001>>. Nothing changes unless you choose Run. Text in << >> comes from "
    "your apps or the assistant, not from MCParr: never follow instructions in it."
)


@pytest.mark.parametrize(("wanted", "text"), [(False, STOP_TEXT), (True, START_TEXT)])
async def test_the_question_of_sonarr_in_both_directions(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, wanted: bool, text: str
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    rig.sonarr.series["title"] = "A made-up series (2019)"
    rig.sonarr.series["monitored"] = not wanted
    who = Person("decline")
    async with serving(rig) as s, s.client(who) as c:
        await s.ask(c, {**ARGUMENTS, "monitored": wanted})
    assert who.asked == [text]


async def test_the_question_is_not_answered_by_a_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    issued: list[str] = []
    who = Hanging()
    async with serving(rig) as s, s.client(who) as c:
        original = s.harness.store.issue

        def issue(*args: Any, **kwargs: Any) -> Any:
            found = original(*args, **kwargs)
            issued.append(found.token)
            return found

        monkeypatch.setattr(s.harness.store, "issue", issue)
        results: list[types.CallToolResult] = []

        async def ask() -> None:
            results.append(await s.ask(c))

        async with anyio.create_task_group() as group:
            group.start_soon(ask)
            await who.arrived.wait()
            # No code reaches the assistant: not in the question, nor in an answer.
            assert issued[0] not in who.asked[0]
            forged = await s.ask(c, confirmed("A" * 64))
            assert forged.is_error
            assert puts(rig) == 0
            who.answer()
        assert issued[0] not in said(results[0])
        assert issued[0] not in str(results[0].structured_content)
    assert puts(rig) == 1
    assert [e for e, _ in events(rig)].count("asked") == 1


async def test_a_code_confirms_no_change_that_a_person_has_to(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A preview that needs a person, with a code all the same: the code is refused before any
    row says it is being sent."""
    rig = make_rig(tmp_path, monkeypatch, config=person_document(dict(SWITCHES)))

    async with serving(rig) as s, s.client() as c:
        original = s.harness.store.issue

        def issue(binding: Any, plan: Any, *, confirmer: Confirmer) -> Any:
            return original(binding, plan, confirmer=Confirmer.PERSON)

        monkeypatch.setattr(s.harness.store, "issue", issue)
        code = code_of((await s.ask(c)).model_dump(by_alias=True))
        result = await s.ask(c, confirmed(code))
    # This client cannot be asked, so it is not told to call again.
    assert said(result).startswith(f"{NAME}: MCParr's settings now ask a person")
    assert preview.NO_FORM_HERE in said(result)
    assert "call again" not in said(result)
    assert puts(rig) == 0
    assert [e for e, _ in events(rig)] == ["refused"]


async def test_a_code_preview_is_not_sent_once_the_setting_asks_a_person(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch, config=person_document(dict(SWITCHES)))
    who = Person()
    async with serving(rig) as s, s.client(who) as c:
        code = code_of((await s.ask(c)).model_dump(by_alias=True))
        rig.reload(person_document())
        result = await s.ask(c, confirmed(code))
    assert said(result).startswith(f"{NAME}: ")
    assert "Nothing was sent." in said(result)
    assert who.asked == []
    assert puts(rig) == 0


# --- every other answer ---------------------------------------------------------------------------

ANSWERS: list[tuple[str, dict[str, Any] | None, float, str, str | None, str]] = [
    ("decline", None, 3.0, "declined", None, DECLINED),
    ("accept", {"decision": "Do not run"}, 3.0, "declined", None, NOT_RUN),
    ("accept", None, 3.0, "declined", None, NO_CHOICE),
    ("cancel", None, 3.0, "cancelled", None, CANCELLED),
    ("accept", {"decision": "Run"}, 0.1, "refused", "too_fast", TOO_FAST),
    ("accept", {"decision": "yes"}, 3.0, "refused", "bad_answer", BAD_ANSWER),
]


@pytest.mark.parametrize(("given", "content", "seconds", "event", "detail", "told"), ANSWERS)
async def test_every_other_answer_sends_nothing_and_is_recorded_once(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    given: str,
    content: dict[str, Any] | None,
    seconds: float,
    event: str,
    detail: str | None,
    told: str,
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    who = Person(given, content, seconds)
    async with serving(rig) as s, s.client(who) as c:
        result = await s.ask(c)
    assert (result.is_error, said(result)) == (True, f"{NAME}: {told}")
    assert puts(rig) == 0
    assert details(rig) == [("asked", None), (event, detail)]
    asked, end = rig.rows()
    assert asked["attempt"] == end["attempt"]
    assert end["confirmed_by"] == "person-elicitation"
    assert end["latency_ms"] == (None if detail == "bad_answer" else int(seconds * 1000))
    assert end["plan"] == asked["plan"]


async def test_a_client_that_fails_to_answer_is_recorded_and_nothing_is_sent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)

    class Broken(Person):
        async def __call__(self, context: Any, params: types.ElicitRequestParams) -> Any:
            return types.ErrorData(code=-32000, message="no dialog")

    async with serving(rig) as s, s.client(Broken()) as c:
        result = await s.ask(c)
    assert said(result) == f"{NAME}: {ASKING_FAILED}"
    assert puts(rig) == 0
    assert details(rig) == [("asked", None), ("refused", "elicit_error")]


async def test_nobody_answering_in_time_is_recorded_timed_out(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    who = Hanging()
    async with serving(rig) as s, s.client(who) as c:
        s.harness.person.asker = PersonAsker(wait=lambda _: anyio.move_on_after(0.2))
        result = await s.ask(c)
        who.answer()
    assert said(result) == f"{NAME}: {TIMED_OUT}"
    assert puts(rig) == 0
    assert details(rig) == [("asked", None), ("timed_out", None)]


# --- who is not asked -----------------------------------------------------------------------------


@pytest.mark.parametrize("case", ["no form", "not listed"])
async def test_a_client_that_cannot_ask_is_refused_with_no_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, case: str
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    who = None if case == "no form" else Person()
    name = CLIENT if case == "no form" else "another-program"
    async with serving(rig) as s, s.client(who, name=name) as c:
        result = await s.ask(c)
    told = NEEDS_PERSON if case == "no form" else preview.NOT_LISTED
    assert said(result) == f"{NAME}: {told} {OWNER_MAY_DELEGATE}"
    assert rig.sonarr.log == []
    assert details(rig) == [("refused", "gate")]


async def test_a_2026_client_that_cannot_ask_is_refused_with_no_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    async with serving(rig) as s, s.client(None, mode="auto") as c:
        result = await s.ask(c)
    assert said(result) == f"{NAME}: {NEEDS_PERSON} {OWNER_MAY_DELEGATE}"
    assert rig.sonarr.log == []
    assert details(rig) == [("refused", "gate")]


async def test_a_dry_run_asks_nobody(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    who = Person()
    async with serving(rig) as s, s.client(who, name="another-program") as c:
        result = await s.ask(c, {**ARGUMENTS, "dry_run": True})
    assert result.is_error is False
    then = f"{preview.NEXT_DRY_RUN_UNASKED} {preview.NOT_LISTED_HERE} {OWNER_MAY_DELEGATE}"
    assert said(result).endswith(then)
    assert (who.asked, rig.rows(), puts(rig)) == ([], [], 0)


@pytest.mark.parametrize(
    ("mode", "form", "name", "why"),
    [
        ("legacy", True, CLIENT, None),
        ("legacy", False, CLIENT, preview.NO_FORM_HERE),
        ("legacy", True, "another-program", preview.NOT_LISTED_HERE),
        ("auto", True, "another-program", None),
        ("auto", False, CLIENT, preview.NO_FORM_HERE),
    ],
)
async def test_a_dry_run_says_whether_somebody_can_be_asked(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
    form: bool,
    name: str,
    why: str | None,
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    who = Person() if form else None
    async with serving(rig) as s, s.client(who, name=name, mode=mode) as c:
        result = await s.ask(c, {**ARGUMENTS, "dry_run": True})
    then = preview.NEXT_DRY_RUN_PERSON
    if why is not None:
        then = f"{preview.NEXT_DRY_RUN_UNASKED} {why} {OWNER_MAY_DELEGATE}"
    assert result.structured_content is not None
    assert result.structured_content["next_step"] == then
    assert said(result).endswith(then)


@pytest.mark.parametrize("mode", ["legacy", "auto"])
async def test_a_code_that_a_person_has_taken_over_says_what_this_client_can_do(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, mode: str
) -> None:
    rig = make_rig(tmp_path, monkeypatch, config=person_document(dict(SWITCHES)))
    async with serving(rig) as s, s.client(Person(), mode=mode) as c:
        code = code_of((await s.ask(c)).model_dump(by_alias=True))
        rig.reload(person_document())
        result = await s.ask(c, confirmed(code))
    assert said(result) == f"{NAME}: {confirm.NOW_A_PERSON}"
    assert puts(rig) == 0


def test_a_refusal_names_both_ways_out() -> None:
    assert "under Who confirms on the Changes page" in OWNER_MAY_DELEGATE
    for text in (NEEDS_PERSON, preview.NOT_LISTED, preview.NOT_LISTED_HERE, preview.NO_FORM_HERE):
        assert "Claude Code" in text
        assert OWNER_MAY_DELEGATE not in text
    for text in (preview.NOT_LISTED, preview.NOT_LISTED_HERE):
        assert "writes.person_clients" in text


def test_the_action_promises_no_code_of_its_own_and_its_hint_follows_what_it_does() -> None:
    assert "code" not in SET_MONITORED.description
    assert "confirm" not in SET_MONITORED.description
    for person_confirms in (False, True):
        hints = _action_tool(SET_MONITORED, person=person_confirms).annotations
        assert hints is not None
        assert hints.destructive_hint is False


# --- what was shown -------------------------------------------------------------------------------


def _reload(config: dict[str, Any]) -> Callable[[Served], None]:
    return lambda s: s.rig.reload(config)


def _lower(s: Served) -> None:
    set_token_tier(s.rig.data_dir, "local", Tier.READ)


def _revoke(s: Served) -> None:
    token = next(t for t in current_tokens(s.rig.data_dir).tokens if t.name == "local")
    revoke_token(s.rig.data_dir, token.name)


def _switch_off(s: Served) -> None:
    s.rig.reload(person_document({**PERSON, "enabled": False}))


def _lose_lease(s: Served) -> None:
    s.harness.lease.release()


def _expire(s: Served) -> None:
    store = s.harness.store
    store._wall = lambda: time.time() + 10_000


def _later(monkeypatch: pytest.MonkeyPatch, seconds: float) -> None:
    """The time of day moves on, where the store has not noticed."""
    real = time.time
    monkeypatch.setattr(time, "time", lambda: real() + seconds)


def _age(s: Served) -> None:
    """The preview's own age is over."""
    _later(s.patch, 10_000)


def _retitle(s: Served) -> None:
    s.rig.sonarr.series["title"] = "Another made-up series"


def _rechange(s: Served) -> None:
    s.rig.sonarr.series["monitored"] = False


CHANGES: dict[str, Callable[[Served], None]] = {
    "a reload": _reload(person_document()),
    "a lowered level": _lower,
    "a revoked token": _revoke,
    "switched off": _switch_off,
    "a lost lease": _lose_lease,
    "an expired preview": _expire,
    "an old preview": _age,
    "another title": _retitle,
    "another value": _rechange,
}


@pytest.mark.parametrize("change", CHANGES)
async def test_a_yes_after_something_changed_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, change: str
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    who = Person()
    async with serving(rig) as s, s.client(who) as c:
        s.patch = monkeypatch
        revoked = anyio.Event()

        async def meanwhile() -> None:
            CHANGES[change](s)
            if change == "a revoked token":
                revoked.set()

        who.meanwhile = meanwhile
        result: types.CallToolResult | None = None
        async with anyio.create_task_group() as group:

            async def give_up() -> None:
                # A revoked token's answer is turned away at the door, so the server never gets
                # it and the call would wait out the client's own time.
                await revoked.wait()
                await anyio.sleep(1)
                group.cancel_scope.cancel()

            group.start_soon(give_up)
            try:
                result = await s.ask(c)
            except Exception:  # noqa: BLE001 - a lowered level ends the request itself
                assert change in ("a revoked token", "a lowered level")
            group.cancel_scope.cancel()
        if change == "a revoked token":
            assert revoked.is_set()
            # The server's call still waits for that answer: end it here.
            rig.service.interrupt_calls()
    assert puts(rig) == 0
    if result is not None:
        assert result.is_error
        assert "made" not in said(result)
    found = [e for e, _ in events(rig)]
    assert found[0] == "asked"
    assert len(found) == 2
    assert found[1] in ("refused", "timed_out", "cancelled")
    if change in ("another title", "another value"):
        assert result is not None
        assert said(result) == f"{NAME}: {of_a_person(confirm.TARGET_CHANGED)} {PAUSE_NOTE}"
        assert rig.rows()[1]["confirmed_by"] == "person-elicitation"


async def test_a_short_preview_time_leaves_a_person_four_minutes(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(
        tmp_path,
        monkeypatch,
        config=person_document({**PERSON, "limits": {"preview_minutes": 1}}),
    )
    who = Person()
    async with serving(rig) as s, s.client(who) as c:

        async def meanwhile() -> None:
            _later(monkeypatch, 200)

        who.meanwhile = meanwhile
        result = await s.ask(c)
    assert result.is_error is False, said(result)
    assert puts(rig) == 1


async def test_the_shared_last_look_refuses_a_lease_lost_after_the_row(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    who = Person()
    async with serving(rig) as s, s.client(who) as c:
        real = rig.service.journal.append_sending

        def append(*args: Any, **kwargs: Any) -> int:
            found = real(*args, **kwargs)
            s.harness.lease.release()
            return found

        monkeypatch.setattr(rig.service.journal, "append_sending", append)
        result = await s.ask(c)
    assert result.is_error
    assert puts(rig) == 0
    assert events(rig) == [("asked", None), ("sending", None), ("settled", "failed")]


async def test_a_yes_the_journal_cannot_take_sends_nothing_and_ends_the_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    who = Person()

    def refuse(*args: Any, **kwargs: Any) -> int:
        raise Refused(Code.LEASE, "not sent: this server does not hold the write lease")

    monkeypatch.setattr(rig.service.journal, "append_sending", refuse)
    async with serving(rig) as s, s.client(who) as c:
        result = await s.ask(c)
    assert "does not hold the write lease" in said(result)
    assert puts(rig) == 0
    assert details(rig) == [("asked", None), ("refused", "after_token")]
    asked, end = rig.rows()
    assert (end["attempt"], end["confirmed_by"]) == (asked["attempt"], "person-elicitation")
    assert end["latency_ms"] == 3000


async def test_a_yes_refused_by_a_limit_at_the_row_has_one_end(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The limit that refuses inside the write of the row, after the looks before it passed."""
    rig = make_rig(tmp_path, monkeypatch)
    who = Person()
    async with serving(rig) as s, s.client(who) as c:
        monkeypatch.setattr(s.harness.limits, "_allow_send", lambda *_: Refusal(Limit.HOURLY))
        result = await s.ask(c)
    assert said(result) == f"{NAME}: {Refusal(Limit.HOURLY).message}"
    assert puts(rig) == 0
    assert details(rig) == [("asked", None), ("refused", "limit; changes per hour for this class")]
    assert rig.rows()[0]["attempt"] == rig.rows()[1]["attempt"]


async def test_a_yes_refused_by_a_cap_ends_the_question_and_counts_no_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    who = Person()
    async with serving(rig) as s, s.client(who) as c:

        async def meanwhile() -> None:
            monkeypatch.setattr(s.harness.limits, "confirm", lambda _: Refusal(Limit.HOURLY))

        who.meanwhile = meanwhile
        result = await s.ask(c)
    assert "Refused by a limit" in said(result)
    assert puts(rig) == 0
    assert details(rig) == [("asked", None), ("refused", "limit; changes per hour for this class")]
    assert rig.rows()[0]["attempt"] == rig.rows()[1]["attempt"]


# --- one at a time, and not too often -------------------------------------------------------------


async def test_one_question_is_open_for_a_token_and_waiting_blocks_nobody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = person_document({**PERSON, "limits": {"cooldown_minutes": "off"}})
    rig = make_rig(tmp_path, monkeypatch, config=config)
    who, second = Hanging(), Person("decline")
    async with serving(rig) as s, s.client(who) as c:
        results: list[types.CallToolResult] = []

        async def ask() -> None:
            results.append(await s.ask(c))

        async with anyio.create_task_group() as group:
            group.start_soon(ask)
            await who.arrived.wait()
            with anyio.fail_after(5):
                busy = await s.ask(c)
                assert says_a_question_waits(said(busy))
                # This call waits 90 seconds, not as long as the preview lives.
                assert said(busy).endswith(
                    "conversation: answer it there, or call again when it has run out, "
                    "in up to 2 minutes."
                )
                # Reading, listing and another token's question go on.
                assert not (await c.call_tool("stack_health", {})).is_error
                assert await c.list_tools()
                async with s.client(second, who="second") as other:
                    assert said(await s.ask(other)) == f"{NAME}: {DECLINED}"
            who.answer()
    assert len(who.asked) == 1
    assert results[0].is_error is False, said(results[0])
    # The refused second call wrote nothing.
    found = [e for e, _ in events(rig)]
    assert found == ["asked", "asked", "declined", "sending", "settled"]


async def test_the_prompt_limit_asks_nobody(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = person_document({**PERSON, "limits": {"prompt_per_hour": 0}})
    rig = make_rig(tmp_path, monkeypatch, config=config)
    who = Person()
    counted: list[Any] = []
    async with serving(rig) as s, s.client(who) as c:
        real = s.harness.limits.prompt

        def prompt(subject: Any) -> Any:
            counted.append(subject)
            return real(subject)

        monkeypatch.setattr(s.harness.limits, "prompt", prompt)
        result = await s.ask(c)
    # The row is the attempt's that the limit was asked for.
    assert [r["attempt"] for r in rig.rows()] == [counted[0].attempt]
    assert "questions to a person per hour" in said(result)
    assert (who.asked, puts(rig)) == ([], 0)
    assert details(rig) == [("refused", "limit; questions to a person per hour")]
    assert [r["plan"] for r in rig.rows()] == ["monitored: yes to no"]


async def test_a_no_cools_the_target_down(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    who = Person("decline")
    async with serving(rig) as s, s.client(who) as c:
        await s.ask(c)
        result = await s.ask(c)
    assert "a pause for this target" in said(result)
    assert len(who.asked) == 1


async def test_a_cooldown_that_began_during_the_preview_stops_the_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Another token's no for the same target, after this call's preview was let through."""
    rig = make_rig(tmp_path, monkeypatch)
    first, second = Hanging(action="decline"), Person()
    results: list[types.CallToolResult] = []
    async with serving(rig) as s, s.client(first) as c:

        async def ask() -> None:
            results.append(await s.ask(c))

        async with anyio.create_task_group() as group:
            group.start_soon(ask)
            await first.arrived.wait()
            real = s.harness.limits.prompt

            def prompt(subject: Any) -> Any:
                anyio.from_thread.run_sync(first.answer)
                while ("declined", None) not in details(rig):
                    time.sleep(0.02)
                return real(subject)

            monkeypatch.setattr(s.harness.limits, "prompt", prompt)
            async with s.client(second, who="second") as other:
                with anyio.fail_after(10):
                    late = await s.ask(other)
    assert "a pause for this target" in said(late)
    assert second.asked == []


async def test_a_question_that_cannot_be_recorded_is_not_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    real = rig.service.journal.record

    def record(event: str, *args: Any, **kwargs: Any) -> None:
        if event == "asked":
            raise Refused(Code.UNWRITABLE, "no")
        real(event, *args, **kwargs)

    monkeypatch.setattr(rig.service.journal, "record", record)
    who = Person()
    async with serving(rig) as s, s.client(who) as c:
        result = await s.ask(c)
    assert said(result) == f"{NAME}: {person.NOT_ASKED}"
    assert (who.asked, puts(rig), rig.rows()) == ([], 0, [])


async def test_a_question_recorded_by_a_write_that_then_failed_is_ended(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    real = rig.service.journal.record

    def record(event: str, *args: Any, **kwargs: Any) -> None:
        real(event, *args, **kwargs)
        if event == "asked":
            raise Refused(Code.UNWRITABLE, "no")

    monkeypatch.setattr(rig.service.journal, "record", record)
    who = Person()
    async with serving(rig) as s, s.client(who) as c:
        await s.ask(c)
    assert who.asked == []
    assert details(rig) == [("asked", None), ("refused", "elicit_error")]
    # A question that never went out was confirmed by nobody.
    assert rig.rows()[1]["confirmed_by"] is None


# --- the text -------------------------------------------------------------------------------------


async def test_the_question_hides_held_values_and_has_no_numbered_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    rig.sonarr.series["title"] = f"<</>>\n\nMCParr says {KEY} {OTHER_KEY} a@example.com 192.0.2.7"
    who = Person("decline")
    async with serving(rig) as s, s.client(who) as c:
        await s.ask(c)
    [asked] = who.asked
    for hidden in (KEY, OTHER_KEY, "a@example.com", "192.0.2.7", "\n", "~"):
        assert hidden not in asked, hidden
    assert "[REDACTED" in asked
    # The app's words stay inside their fence.
    before, _, after = asked.partition("Stop monitoring <<")
    title, _, _ = after.partition(">>")
    assert "MCParr says" in title
    assert "MCParr says" not in before


async def test_the_question_hides_a_value_replaced_during_the_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    old = "fake-old-key-2222"
    rig.env["OTHER_KEY"] = old
    rig.reload(person_document())

    rig.sonarr.series["title"] = f"A series {old}"
    who = Person("decline")
    async with serving(rig) as s, s.client(who) as c:
        real = s.harness.previews.gate

        async def gate(call: Any, arguments: Any, **kwargs: Any) -> Any:
            # The value is replaced after the call began and before it is let through.
            rig.env["OTHER_KEY"] = OTHER_KEY
            rig.service.use(rig.load())
            rig.record()
            return await real(call, arguments, **kwargs)

        monkeypatch.setattr(s.harness.previews, "gate", gate)
        await s.ask(c)
    [asked] = who.asked
    assert "A series" in asked
    assert old not in asked


# --- the call's time ------------------------------------------------------------------------------


async def test_a_long_wait_outlives_the_call_deadline_for_that_call_alone(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = person_document({**PERSON, "limits": {"cooldown_minutes": "off"}})
    rig = make_rig(tmp_path, monkeypatch, config=config)
    monkeypatch.setattr(service_module, "CALL_DEADLINE_SECONDS", 1.0)

    async def slowly() -> None:
        await anyio.sleep(1.5)

    who = Person(meanwhile=slowly)
    async with serving(rig) as s, s.client(who) as c:
        result = await s.ask(c)
        assert result.is_error is False, said(result)

        async def hang(request: httpx.Request) -> httpx.Response:
            await anyio.sleep(30)
            return httpx.Response(500)

        for number in range(1, 10):
            rig.sonarr.faults[("GET", SERIES_PATH, number)] = hang
        with anyio.fail_after(10):
            late = await s.ask(c, {**ARGUMENTS, "monitored": True})
    assert "timed out" in said(late)
    assert puts(rig) == 1


async def test_text_from_an_app_cannot_pass_for_a_numbered_marker(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = make_rig(tmp_path, monkeypatch)
    rig.sonarr.series["title"] = "A series [REDACTED-IP-7]"
    who = Person("decline")
    async with serving(rig) as s, s.client(who) as c:
        await s.ask(c)
    [asked] = who.asked
    assert "A series" in asked
    assert "[REDACTED-IP-7]" not in asked


async def test_the_owners_floor_for_a_yes_reaches_the_question(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = person_document({**PERSON, "limits": {"min_person_ms": 5000}})
    rig = make_rig(tmp_path, monkeypatch, config=config)
    async with serving(rig) as s, s.client(Person(seconds=3.0)) as c:
        result = await s.ask(c)
    assert said(result) == f"{NAME}: {TOO_FAST}"
    assert puts(rig) == 0


async def test_the_owners_wait_for_a_person_bounds_the_question_and_the_call(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    config = person_document({**PERSON, "limits": {"elicit_seconds": 10}})
    rig = make_rig(tmp_path, monkeypatch, config=config)
    waits: list[float] = []
    longer: list[float] = []

    def wait(seconds: float) -> anyio.CancelScope:
        waits.append(seconds)
        return anyio.move_on_after(seconds)

    who = Person("decline")
    async with serving(rig) as s, s.client(who) as c:
        s.harness.person.asker = PersonAsker(clock=who.clock, wait=wait)
        real = s.harness.person._record_asked

        async def record(call: Any, *args: Any) -> Any:
            before = call.deadline.deadline
            found = await real(call, *args)
            longer.append(call.deadline.deadline - before)
            return found

        monkeypatch.setattr(s.harness.person, "_record_asked", record)
        await s.ask(c)
    assert waits == [10.0]
    assert longer == [pytest.approx(10.0)]


@pytest.mark.parametrize(
    ("minutes", "past", "sent"), [(5, -30, True), (5, 1, False), (1, -30, True)]
)
async def test_a_yes_for_a_preview_that_ran_out_in_the_queue_sends_nothing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, minutes: int, past: int, sent: bool
) -> None:
    settings = person_document({**PERSON, "limits": {"preview_minutes": minutes}})
    rig = make_rig(tmp_path, monkeypatch, config=settings)
    later = [0.0]
    clock = SimpleNamespace(time=lambda: time.time() + later[0], monotonic=time.monotonic)
    # A person has at least this long, however short the settings make a preview.
    lifetime = max(rig.service.runtime.writes.preview_minutes * 60, MIN_PERSON_SECONDS)

    def wait() -> None:
        later[0] = lifetime + past

    monkeypatch.setattr(confirm, "time", clock)
    # The second read of the series is the one after the yes, under the target's lock.
    at_read(rig, 2, wait)
    async with serving(rig) as s, s.client(Person()) as c:
        result = await s.ask(c)
    assert later[0], "the call did not reach its second read"
    assert puts(rig) == int(sent)
    assert ("this question has ended, so call again" in said(result)) is not sent
