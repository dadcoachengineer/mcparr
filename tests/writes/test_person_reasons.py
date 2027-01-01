"""A plan can say that a person has to confirm its change. Whatever the action's default and the
owner's setting, the assistant then confirms nothing: the matrix below, the reason that appears or
goes away between the preview and the confirm, and a torrent whose tracker is not known to be
public.

The action is the Sonarr one with a plan that adds what each test says, so that the whole path is
the shipped one."""

from __future__ import annotations

import contextlib
import itertools
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

import pytest
from test_http import INITIALIZE

from mcparr.service import MAY_ASK_INSTRUCTIONS
from mcparr.writes.actions.sonarr import SET_MONITORED
from mcparr.writes.classes import (
    ActionClass,
    Confirmer,
    PersonReason,
    Privacy,
    Tier,
    reason_sentences,
)
from mcparr.writes.elicit import OWNER_MAY_DELEGATE
from mcparr.writes.preview import Previews
from mcparr.writes.spec import ActionSpec, ActionSpecError, Plan, PlanContext, Target
from mcparr.writes.token import Binding, PreviewError, PreviewStore, Turn, fingerprint
from writes.action_fixtures import action
from writes.person_rig import CLIENT, PERSON, Person, make_rig, person_document, serving
from writes.preview_rig import ARGUMENTS, NAME, Rig, code_of, document, said
from writes.test_person_2026 import legs
from writes.test_tier_http import ask, message

pytestmark = pytest.mark.anyio

SENTENCE = {reason: reason_sentences({reason})[0] for reason in PersonReason}
# The same after a yes, when there is nothing left to confirm.
HAD = {reason: reason_sentences({reason}, past=True)[0] for reason in PersonReason}
DRY = {**ARGUMENTS, "dry_run": True}


@dataclass
class Reads:
    """What the plan says beside Sonarr's answer. A test changes it between two calls."""

    reasons: frozenset[PersonReason] = frozenset()
    privacy: Privacy | None = None


def spec(reads: Reads, **changed: Any) -> ActionSpec:
    async def plan(context: PlanContext, arguments: Any) -> Plan:
        found = await SET_MONITORED.plan(context, arguments)
        return replace(found, person_reasons=reads.reasons, privacy=reads.privacy)

    values: dict[str, Any] = {"plan": plan, "plan_reasons": frozenset(PersonReason), **changed}
    return replace(SET_MONITORED, **values)


def by_model(reads: Reads, **changed: Any) -> ActionSpec:
    """An action whose default is the assistant."""
    return spec(reads, confirmer=None, owner_may_delegate=False, **changed)


def writes(owner: str | None) -> dict[str, Any]:
    confirmers = {} if owner is None else {NAME: owner}
    return {**PERSON, "confirmers": confirmers, "person_clients": [CLIENT]}


def puts(rig: Rig) -> int:
    return len(rig.sonarr.writes)


@contextlib.asynccontextmanager
async def served(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    action: ActionSpec,
    *,
    owner: str | None = None,
    can_ask: bool = True,
    person: Person | None = None,
) -> Any:
    rig = make_rig(tmp_path, monkeypatch, config=person_document(writes(owner)), action=action)
    answers = (person or Person()) if can_ask else None
    async with serving(rig) as s, s.client(answers) as client:
        yield s, client, answers


MATRIX = list(
    itertools.product(
        ("model", "person"),  # the action's default
        (None, "model", "person"),  # the owner's setting
        (None, *PersonReason),  # what the plan reads
        (True, False),  # the client can be asked
        (False, True),  # dry run
    )
)


@pytest.mark.parametrize(("default", "owner", "reason", "can_ask", "dry_run"), MATRIX)
async def test_who_confirms(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    default: str,
    owner: str | None,
    reason: PersonReason | None,
    can_ask: bool,
    dry_run: bool,
) -> None:
    reads = Reads(frozenset() if reason is None else frozenset({reason}))
    made = by_model(reads) if default == "model" else spec(reads)
    delegable = default == "person"
    if reason is not None:
        person_confirms = True
    elif delegable:
        person_confirms = owner != "model"
    else:
        person_confirms = owner == "person"
    async with served(tmp_path, monkeypatch, made, owner=owner, can_ask=can_ask) as (
        s,
        client,
        answers,
    ):
        result = await s.ask(client, DRY if dry_run else ARGUMENTS)
        text = said_of(result)
        structured = result.structured_content or {}
        asked = [] if answers is None else answers.asked
        sent = puts(s.rig)
    # Once a person has said yes, the sentence is in the past.
    applied = not dry_run and person_confirms and can_ask
    sentence = None if reason is None else (HAD if applied else SENTENCE)[reason]
    # Whether the answer may offer the owner's way out: a real setting, and no reason.
    way_out = delegable and reason is None
    if dry_run:
        assert (structured["status"], asked, sent) == ("dry_run", [], 0)
        assert "confirm_token" not in structured
        assert (OWNER_MAY_DELEGATE in text) is (person_confirms and not can_ask and way_out)
    elif not person_confirms:
        assert (structured["status"], asked, sent) == ("preview", [], 0)
        assert structured["confirm_token"]
    elif can_ask:
        assert (structured["status"], len(asked), sent) == ("applied", 1, 1)
        # Why a person is asked is not said to that person where the question shows it.
        shown = reason in (PersonReason.MANY, PersonReason.SHOW)
        assert reason is None or (SENTENCE[reason] in asked[0]) is not shown
    else:
        assert result.is_error
        assert (asked, sent) == ([], 0)
        assert "needs a person" in text
        assert (OWNER_MAY_DELEGATE in text) is way_out
    if sentence is None:
        assert "to confirm this change" not in text
        assert "person_needed" not in structured
    else:
        assert sentence in text
        if not result.is_error:
            assert structured["person_needed"] == [sentence]


def said_of(result: Any) -> str:
    return "\n".join(block.text for block in result.content if block.type == "text")


async def test_a_reason_that_was_not_declared_still_needs_a_person(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = Reads(frozenset({PersonReason.NEW_NAME}))
    made = by_model(reads, plan_reasons=frozenset())
    async with served(tmp_path, monkeypatch, made, can_ask=False) as (s, client, _):
        result = await s.ask(client)
        assert result.is_error
        assert SENTENCE[PersonReason.NEW_NAME] in said_of(result)
        assert puts(s.rig) == 0


async def test_an_old_client_that_is_not_listed_gets_the_reason_too(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = Reads(frozenset({PersonReason.NOT_SAFE_TO_RESTART}))
    rig = make_rig(tmp_path, monkeypatch, action=spec(reads))
    async with serving(rig) as s, s.client(Person(), name="unlisted") as client:
        result = await s.ask(client)
        text = said_of(result)
        assert result.is_error
        assert puts(rig) == 0
        assert SENTENCE[PersonReason.NOT_SAFE_TO_RESTART] in text
        assert "writes.person_clients" in text
        assert OWNER_MAY_DELEGATE not in text


async def test_a_2026_client_that_cannot_ask_gets_the_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = Reads(frozenset({PersonReason.NEW_NAME}))
    rig = Rig(tmp_path, monkeypatch, action=by_model(reads))
    async with rig.running() as c:
        result = await c.modern()
    assert result["isError"]
    assert puts(rig) == 0
    assert SENTENCE[PersonReason.NEW_NAME] in said(result)


@pytest.mark.parametrize("reason", [None, PersonReason.NEW_NAME])
async def test_the_asking_itself_offers_no_way_out_for_a_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reason: PersonReason | None
) -> None:
    """The preview refuses a client that cannot be asked. Were it to let one through, the
    asking would refuse it too, and offers the owner's setting only where that would help."""
    reads = Reads(frozenset() if reason is None else frozenset({reason}))
    monkeypatch.setattr(Previews, "_askable", lambda *a, **k: None)
    async with served(tmp_path, monkeypatch, spec(reads), can_ask=False) as (s, client, _):
        result = await s.ask(client)
        assert result.is_error
        assert puts(s.rig) == 0
        assert (OWNER_MAY_DELEGATE in said_of(result)) is (reason is None)


async def test_a_reason_that_appears_after_the_preview_ends_the_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = Reads()
    rig = Rig(tmp_path, monkeypatch, action=spec(reads))
    async with rig.running() as c:
        code = code_of(await c.call())
        reads.reasons = frozenset({PersonReason.NEW_NAME})
        result = await c.call({**ARGUMENTS, "confirm_token": code})
        text = said(result)
        assert result["isError"]
        assert puts(rig) == 0
        assert SENTENCE[PersonReason.NEW_NAME] in text
        assert "this code can no longer be used" in text
        assert OWNER_MAY_DELEGATE not in text
        assert "Nothing was sent." in text
        # The code is used up: the reason going away again does not bring it back.
        reads.reasons = frozenset()
        await c.call({**ARGUMENTS, "confirm_token": code})
    assert puts(rig) == 0
    assert [row["event"] for row in rig.rows()] == ["refused"]


@pytest.mark.parametrize(
    ("before", "after"),
    [
        (frozenset(), frozenset({PersonReason.NEW_NAME})),
        (frozenset({PersonReason.NEW_NAME}), frozenset()),
        (
            frozenset({PersonReason.NEW_NAME}),
            frozenset({PersonReason.NEW_NAME, PersonReason.NOT_SAFE_TO_RESTART}),
        ),
    ],
)
async def test_a_yes_counts_for_the_reasons_that_were_shown(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    before: frozenset[PersonReason],
    after: frozenset[PersonReason],
) -> None:
    reads = Reads(before)

    async def change() -> None:
        reads.reasons = after

    async with served(tmp_path, monkeypatch, spec(reads), person=Person(meanwhile=change)) as (
        s,
        client,
        answers,
    ):
        result = await s.ask(client)
        assert answers is not None
        assert len(answers.asked) == 1
        assert result.is_error
        assert "The target changed since the preview" in said_of(result)
        assert puts(s.rig) == 0


# --- torrents -------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("privacy", "reason"),
    [
        (Privacy.PRIVATE, PersonReason.PRIVATE_TRACKER),
        (Privacy.UNKNOWN, PersonReason.UNKNOWN_TRACKER),
        (None, PersonReason.UNKNOWN_TRACKER),  # the action forgot to say
    ],
)
@pytest.mark.parametrize("owner", [None, "model"])
async def test_a_torrent_that_is_not_known_to_be_public_needs_a_person(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    privacy: Privacy | None,
    reason: PersonReason,
    owner: str | None,
) -> None:
    made = spec(Reads(privacy=privacy), targets_torrent=True, plan_reasons=frozenset())
    async with served(tmp_path, monkeypatch, made, owner=owner, can_ask=False) as (s, client, _):
        result = await s.ask(client)
        assert result.is_error
        assert puts(s.rig) == 0
        assert SENTENCE[reason] in said_of(result)
        assert OWNER_MAY_DELEGATE not in said_of(result)


async def test_a_public_torrent_is_confirmed_as_any_other_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = spec(Reads(privacy=Privacy.PUBLIC), targets_torrent=True, plan_reasons=frozenset())
    rig = Rig(tmp_path, monkeypatch, action=made)
    async with rig.running() as c:
        code = code_of(await c.call())
        result = await c.call({**ARGUMENTS, "confirm_token": code})
    assert result["structuredContent"]["status"] == "applied"
    assert puts(rig) == 1


@pytest.mark.parametrize("privacy", [Privacy.PRIVATE, Privacy.UNKNOWN, None])
async def test_a_torrent_that_turns_private_after_the_preview_is_not_sent_by_the_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, privacy: Privacy | None
) -> None:
    reads = Reads(privacy=Privacy.PUBLIC)
    rig = Rig(tmp_path, monkeypatch, action=spec(reads, targets_torrent=True))
    async with rig.running() as c:
        code = code_of(await c.call())
        reads.privacy = privacy
        result = await c.call({**ARGUMENTS, "confirm_token": code})
    assert result["isError"]
    assert puts(rig) == 0
    assert "this code can no longer be used" in said(result)


@pytest.mark.parametrize("after", [Privacy.PUBLIC, Privacy.UNKNOWN])
async def test_a_yes_for_a_private_torrent_is_not_one_for_what_it_turns_into(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, after: Privacy
) -> None:
    reads = Reads(privacy=Privacy.PRIVATE)

    async def flip() -> None:
        reads.privacy = after

    made = spec(reads, targets_torrent=True)
    async with served(tmp_path, monkeypatch, made, person=Person(meanwhile=flip)) as (
        s,
        client,
        _,
    ):
        result = await s.ask(client)
        assert result.is_error
        assert puts(s.rig) == 0


async def test_a_plan_that_speaks_of_a_tracker_without_a_torrent_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch, action=spec(Reads(privacy=Privacy.PUBLIC)))
    async with rig.running() as c:
        result = await c.call()
    assert result["isError"]
    assert puts(rig) == 0
    assert "internal error; nothing was sent" in said(result)


# --- what is said before there is a plan ----------------------------------------------------------


async def test_the_description_and_the_instructions_say_that_a_person_may_be_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = spec(Reads(), plan_reasons=frozenset({PersonReason.NEW_NAME}))
    rig = Rig(tmp_path, monkeypatch, action=made)
    async with rig.running() as c:
        headers = await c.headers("local")
        listed = message(await ask(c.http, headers, "tools/list"))["result"]["tools"]
        [tool] = [t for t in listed if t["name"] == NAME]
        fresh = {k: v for k, v in headers.items() if k != "mcp-session-id"}
        greeting = message(await c.http.post("/mcp", json=INITIALIZE, headers=fresh))
    assert (
        "A person has to confirm a change when the change makes a new name" in (tool["description"])
    )
    assert "torrent" not in tool["description"]
    assert greeting["result"]["instructions"].endswith(MAY_ASK_INSTRUCTIONS)


@pytest.mark.parametrize("owner", ["model", "person"])
async def test_a_tool_with_no_reason_to_give_says_nothing_of_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, owner: str
) -> None:
    """The shipped action: its description and the greeting are what they were."""
    rig = Rig(tmp_path, monkeypatch, config=document(writes(owner)))
    async with rig.running() as c:
        headers = await c.headers("local")
        listed = message(await ask(c.http, headers, "tools/list"))["result"]["tools"]
        [tool] = [t for t in listed if t["name"] == NAME]
        fresh = {k: v for k, v in headers.items() if k != "mcp-session-id"}
        greeting = message(await c.http.post("/mcp", json=INITIALIZE, headers=fresh))
    assert "has to confirm a change when" not in tool["description"]
    assert MAY_ASK_INSTRUCTIONS not in greeting["result"]["instructions"]


def test_the_reasons_of_a_spec_are_a_frozenset_of_reasons() -> None:
    for wrong in ({PersonReason.NEW_NAME}, frozenset({"new_name"})):
        with pytest.raises(ActionSpecError, match="plan_reasons"):
            action(plan_reasons=wrong)


@pytest.mark.parametrize(
    "wrong",
    [
        {"person_reasons": {PersonReason.NEW_NAME}},
        {"person_reasons": frozenset({"new_name"})},
        {"privacy": "public"},
        {"items": ["one"]},
        {"items": (1,)},
    ],
)
def test_a_plan_holds_its_own_types(wrong: dict[str, Any]) -> None:
    with pytest.raises(TypeError):
        Plan(target=Target("a:1", "A"), changes=(), facts={}, **wrong)


# --- the store, whatever it is told ---------------------------------------------------------------


@pytest.mark.parametrize("reason", list(PersonReason))
async def test_the_store_asks_a_person_for_a_plan_with_a_reason(reason: PersonReason) -> None:
    binding = Binding(
        tool=NAME,
        instance="sonarr",
        origin="origin",
        action_class=ActionClass.LOCAL,
        token_id="t",
        tier=Tier.LOCAL,
        arguments={},
        session="s",
    )
    plan = Plan(target=Target("a:1", "A"), changes=(), facts={}, person_reasons=frozenset({reason}))
    store = PreviewStore()
    issued = store.issue(binding, plan, confirmer=Confirmer.MODEL)
    async with store.confirming(issued.token, binding) as turn:
        assert isinstance(turn, Turn)
        assert turn.needs_person
        assert turn.check_state(plan)
        with pytest.raises(PreviewError):
            turn.sending()


@pytest.mark.parametrize(
    "changed",
    [
        {"person_reasons": frozenset({PersonReason.NEW_NAME})},
        {"privacy": Privacy.PUBLIC},
        {"items": ("one",)},
    ],
)
def test_the_fingerprint_holds_what_a_plan_reads(changed: dict[str, Any]) -> None:
    plain = Plan(target=Target("a:1", "A"), changes=(), facts={})
    assert fingerprint(replace(plain, **changed)) != fingerprint(plain)


# --- what is said once nothing is left to confirm ------------------------------------------------


async def test_a_change_that_is_already_done_says_nothing_of_a_person(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = Reads(frozenset({PersonReason.NEW_NAME}))
    rig = Rig(tmp_path, monkeypatch, action=spec(reads))
    rig.sonarr.series["monitored"] = False
    async with rig.running() as c:
        result = await c.call()
    assert result["structuredContent"]["status"] == "no_change"
    assert "person_needed" not in result["structuredContent"]
    assert "to confirm this change" not in said(result)


async def test_a_repeated_answer_keeps_why_a_person_was_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    reads = Reads(frozenset({PersonReason.NEW_NAME}))
    rig = make_rig(tmp_path, monkeypatch, action=spec(reads))
    async with serving(rig) as s, legs(s) as c:
        state = await c.ask()
        first = await c.reply(state)
        again = await c.reply(state)
    assert puts(rig) == 1
    assert again.structured_content is not None
    assert again.structured_content["replayed"] is True
    for result in (first, again):
        assert result.structured_content is not None
        assert result.structured_content["person_needed"] == [HAD[PersonReason.NEW_NAME]]


async def test_the_stored_plan_holds_the_torrents_reason(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The store asks for a person by the plan's own reasons, so the one a tracker gives is
    written into the plan."""
    reads = Reads(privacy=Privacy.PRIVATE)
    made = by_model(reads, targets_torrent=True, plan_reasons=frozenset())
    issued: list[Plan] = []
    issue = PreviewStore.issue

    def issuing(self: PreviewStore, binding: Binding, plan: Plan, **kwargs: Any) -> Any:
        issued.append(plan)
        return issue(self, binding, plan, **kwargs)

    monkeypatch.setattr(PreviewStore, "issue", issuing)
    async with served(tmp_path, monkeypatch, made) as (s, client, _):
        await s.ask(client)
    assert [plan.person_reasons for plan in issued] == [{PersonReason.PRIVATE_TRACKER}]
