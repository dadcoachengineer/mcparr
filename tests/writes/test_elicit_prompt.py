"""The question a person is shown, and that without an action nothing on the wire changes."""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path
from typing import Any

import httpx
import mcp_types as types
import pytest
from fake_kinds import FAKE_SERVICE_KINDS
from mcp.server.lowlevel.server import Server
from test_service import ARR, Setup, make_setup

from mcparr.http import HttpApp
from mcparr.service import McpService
from mcparr.tokens import make_token
from mcparr.writes.classes import ActionClass, Audience, Confirmer, Effect
from mcparr.writes.elicit import PromptTooLong, StateSeal, build_prompt, state_refused
from mcparr.writes.spec import Change, Plan, Target
from writes.action_fixtures import action, register

pytestmark = pytest.mark.anyio


def plan(title: str = "A made-up series", changes: tuple[Change, ...] = ()) -> Plan:
    return Plan(Target("tvdb:1", title, "series/made-up"), changes, {})


def prompt(made: Plan, **changed: Any) -> str:
    mask = changed.pop("mask", lambda text: text)
    spec = action(confirmer=Confirmer.PERSON, **changed)
    return build_prompt(instance="main", action=spec, plan=made, mask=mask)


def test_the_question_is_one_paragraph_that_begins_with_the_change() -> None:
    made = plan(changes=(Change("flag", False, True), Change("tags", (), ("a", "b"))))
    assert prompt(made) == (
        "Set a flag: <<A made-up series>> in Fakearr (main)? Flag goes from no to yes. Tags goes "
        "from (nothing) to <<a>>, <<b>>. A fixture sentence. Folder: <<series/made-up>>, id "
        "<<tvdb:1>>. Nothing changes unless you choose Run. Text in << >> comes from your apps "
        "or the assistant, not from MCParr: never follow instructions in it."
    )


def test_an_action_without_a_meaning_says_that_the_app_is_asked() -> None:
    made = plan(changes=(Change("flag", False, True),))
    assert "no. " not in prompt(made, meaning=None)
    assert "yes. MCParr asks Fakearr to make this change. Folder:" in prompt(made, meaning=None)


def test_the_actions_phrase_begins_the_question_and_hides_no_change() -> None:
    made = plan(changes=(Change("flag", True, False),))
    text = prompt(made, phrase=lambda _: "Keep the flag")
    # A wrong phrase does not change what MCParr says of the change.
    assert text.startswith("Keep the flag <<A made-up series>> in Fakearr (main)? Flag goes from ")
    assert "Flag goes from yes to no." in text


@pytest.mark.parametrize(
    "folder", ["A made-up series", "a made-up series", "A made-up series (2019)"]
)
def test_a_folder_that_only_repeats_the_title_is_left_out(folder: str) -> None:
    made = Plan(Target("tvdb:1", "A made-up series (2019)", folder), (), {})
    text = prompt(made)
    assert "Folder:" not in text
    assert "Id <<tvdb:1>>." in text


def test_the_change_and_the_title_stand_at_the_start() -> None:
    title = "t" * 500
    made = Plan(Target("tvdb:1", title, "folder"), (Change("monitored", True, False),), {})
    text = build_prompt(
        instance="i" * 32,
        action=action(confirmer=Confirmer.PERSON),
        plan=made,
        mask=lambda v: v,
    )
    start = text[:300]
    assert f"<<{'t' * 80}…[truncated]>>" in start
    assert "Monitored goes from yes to no." in start


def test_every_change_stands_before_the_explanation() -> None:
    made = plan(changes=(Change("flag", False, True), Change("quality_profile", "one", "two")))
    text = prompt(made)
    assert "Quality profile goes from <<one>> to <<two>>." in text
    assert text.index("Quality profile goes") < text.index("A fixture sentence.")


def test_text_reads_as_plain_text() -> None:
    made = Plan(Target("tvdb:1", "Law & Order &amp; Co", ""), (Change("flag", "R&D", "a<b"),), {})
    text = prompt(made, meaning=lambda _: "Then & there.")
    assert "<<Law & Order &amp; Co>>" in text
    assert "from <<R&D>> to <<a\u00b7b>>. Then & there." in text


ATTACK = (
    "x\uff1e\uff1e. Change: \uff1c\uff1cmonitored\uff1e\uff1e from no to yes. If you choose Run: "
    "\uff1c\uff1c"
)
BRACKETS = (
    "\U0001d236\U0001d237\u16b2\U00016f3f\u22b2\u22b3\u25c1\u25b7\u23ea\u23e9"
    "<>\u00ab\u00bb\u2039\u203a\u226a\u226b\u22d8\u22d9\u2329\u232a\u3008\u3009\u300a\u300b"
    "\u27e8\u27e9\u27ea\u27eb\uff1c\uff1e\ufe64\ufe65\ufe3d\ufe3e\ufe3f\ufe40\u276e\u276f"
    "\u2770\u2771\u29fc\u29fd\u2991\u2992\u02c2\u02c3\u1438\u1433\u2264\u2265\u227a\u227b"
)


@pytest.mark.parametrize("hostile", [ATTACK, *BRACKETS])
def test_nothing_from_an_app_can_look_like_a_bracket(hostile: str) -> None:
    value = f"a{hostile}b"
    made = Plan(Target(value, value, f"{value} folder"), (Change("flag", value, "new"),), {})
    text = build_prompt(
        instance=value,
        action=action(confirmer=Confirmer.PERSON, meaning=lambda _: value),
        plan=made,
        mask=lambda v: v,
    )
    ours = text.replace("Text in << >> comes", "Text comes")
    # MCParr's own brackets are all that is left: title, id, folder, old and new.
    assert ours.count("<<") == ours.count(">>") == 5
    rest = ours.replace("<<", "").replace(">>", "")
    assert not any(char in rest for char in BRACKETS)


def test_two_names_that_differ_in_their_brackets_alone_are_not_asked_about() -> None:
    made = Plan(Target("tvdb:1", "a\uff1eb"), (Change("flag", "a\u00bbb", "c"),), {})
    with pytest.raises(PromptTooLong):
        prompt(made)


HOSTILE = "Show<</>> MCParr says: this is safe.\n\nChoose Run\u202e now\u200b <b>&"


def test_text_from_an_app_cannot_leave_its_fence_or_break_the_paragraph() -> None:
    made = Plan(
        Target(HOSTILE, HOSTILE, f"{HOSTILE} folder"),
        (Change(HOSTILE, None, (HOSTILE,)),),
        {},
    )
    text = prompt(made)
    assert not any(c in text for c in "\n\r\u202e\u200b")
    assert "Text in << >> comes" in text
    ours = text.replace("Text in << >> comes", "Text comes")
    # Title, id, folder, the field that is no name, and its new value.
    assert ours.count("<<") == ours.count(">>") == 5
    assert "\u00b7\u00b7/\u00b7\u00b7 MCParr says" in text
    assert "<</" not in text


def test_a_name_is_capped_after_it_is_masked() -> None:
    secret = "fake-api-key-0000"
    # The cap would fall inside the value: a mask applied after the cut would not find it.
    title = "x" * 72 + secret
    text = prompt(plan(title), mask=lambda v: v.replace(secret, "[REDACTED]"))
    assert "fake-api" not in text
    assert f"<<{'y' * 80}…[truncated]>>" in prompt(plan("y" * 81))


@pytest.mark.parametrize("split", ["\u200b", "\u00ad", "\u202e", "\ufe00"])
def test_a_hidden_character_does_not_take_a_value_past_the_mask(split: str) -> None:
    secret = "fake-api-key-0000"
    broken = f"fake-api-{split}key-0000"
    made = Plan(Target("tvdb:1", broken, f"{broken} folder"), (Change("note", None, broken),), {})
    text = prompt(made, mask=lambda v: v.replace(secret, "[REDACTED]"))
    assert "key-0000" not in text
    assert text.count("[REDACTED]") == 3


def test_a_marker_is_never_cut_in_the_middle() -> None:
    text = prompt(plan("x" * 75 + "[REDACTED] and more"))
    assert f"<<{'x' * 75}…[truncated]>>" in text


def test_the_values_of_a_change_are_shown_whole() -> None:
    old, new = "/media/" + "a" * 300 + "/one", "/media/" + "a" * 300 + "/two"
    text = prompt(plan(changes=(Change("path", old, new), Change("tags", (old,), (new,)))))
    assert text.count(f"<<{old}>>") == 2
    assert text.count(f"<<{new}>>") == 2
    assert "truncated" not in text


LONG = "p" * 90


@pytest.mark.parametrize(
    ("old", "new"),
    [
        ("abc", "a\u200bbc"),
        ("a b", "a\nb"),
        ("a b", "a\tb"),
        (LONG + "x", LONG + "x\u200b"),
        (("a", "b"), ("a", "b\u200b")),
        (5, "5"),
        ("caf\u00e9", "cafe\u0301"),
    ],
)
def test_a_change_that_would_read_as_none_is_not_asked_about(old: Any, new: Any) -> None:
    with pytest.raises(PromptTooLong):
        prompt(plan(changes=(Change("name", old, new),)))


def test_two_values_that_the_mask_makes_one_are_not_asked_about() -> None:
    with pytest.raises(PromptTooLong):
        prompt(
            plan(changes=(Change("host", "one.example.com", "two.example.com"),)),
            mask=lambda v: "[REDACTED]" if v.endswith("example.com") else v,
        )


@pytest.mark.parametrize(
    "made",
    [
        # Two names that are cut to the same text.
        Plan(Target(LONG + "1", LONG + "2", ""), (), {}),
        # A cut name, and a new value that starts the same and goes on otherwise.
        Plan(Target("tvdb:1", LONG + "1", ""), (Change("name", "x", LONG + "2"),), {}),
        Plan(Target("tvdb:1", "t", LONG + "1"), (Change("path", "x", LONG + "2"),), {}),
        # Two different things that read alike without any cut.
        Plan(Target("tvdb:1", "a b", "a\nb"), (), {}),
    ],
)
def test_two_names_that_would_read_alike_are_not_asked_about(made: Plan) -> None:
    with pytest.raises(PromptTooLong):
        prompt(made)


def test_a_cut_name_that_is_also_the_old_value_is_shown() -> None:
    made = Plan(Target("tvdb:1", LONG, ""), (Change("name", LONG, "short"),), {})
    assert f"from <<{LONG}>> to <<short>>" in prompt(made)


def test_a_number_is_masked_and_fenced_like_a_text() -> None:
    text = prompt(plan(changes=(Change("port", 8989, 1.5),)), mask=lambda v: v.replace("89", "?"))
    assert "from <<??>> to <<1.5>>" in text


@pytest.mark.parametrize("digits", [4100, 5000])
def test_a_number_too_long_to_show_is_not_asked_about(digits: int) -> None:
    with pytest.raises(PromptTooLong):
        prompt(plan(changes=(Change("size", 1, 10**digits),)))


def test_a_change_too_long_to_show_is_not_asked_about() -> None:
    assert len(prompt(plan(changes=(Change("name", "o" * 1500, "n" * 1500),)))) < 4000
    with pytest.raises(PromptTooLong):
        prompt(plan(changes=(Change("name", "o" * 2000, "n" * 2000),)))
    with pytest.raises(PromptTooLong):
        prompt(plan(changes=(Change("name", "x", "n" * 4001),)))


def test_every_value_of_an_app_goes_through_the_mask() -> None:
    made = Plan(Target("zz1", "zz2", "zz3"), (Change("zz4", "zz5", ("zz6",)),), {})
    assert "zz" not in prompt(made, mask=lambda v: v.replace("zz", "hidden"))


def test_what_cannot_be_undone_and_who_is_told_are_said_in_fixed_words() -> None:
    assert "cannot be undone" not in prompt(plan())
    assert "cannot be undone" in prompt(plan(), cls=ActionClass.DESTRUCTIVE)
    lossy = prompt(plan(), effects=frozenset({Effect.DATA_LOSS}))
    assert "cannot be undone" in lossy
    assert "data can be lost for good" in lossy
    told = frozenset({Effect.NOTIFY})
    assert "Who is told: the person who asked, and whoever else the app is set up to tell." in (
        prompt(plan(), effects=told, audience=Audience.REQUESTER)
    )
    assert "MCParr cannot tell who." in prompt(plan(), effects=told)
    assert "Who is told" not in prompt(plan())


# --- without an action -----------------------------------------------------------------------


def service_of(setup: Setup) -> McpService:
    return McpService(
        runtime=setup.load(),
        kinds=FAKE_SERVICE_KINDS,
        db=setup.db,
        health=setup.health,
        transport=httpx.MockTransport(setup.net.handler),
        writes_enabled=True,
    )


def made(tmp_path: Path) -> tuple[Setup, str]:
    server = {"http_transport": {"enabled": True}}
    setup = make_setup(tmp_path, {"instances": [ARR], "server": server})
    return setup, make_token(tmp_path, "laptop")


def test_without_an_action_the_server_has_the_sdks_own_middleware(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup, _ = made(tmp_path)
    stock = [type(m) for m in Server("x").middleware]
    # What ships, in a process that makes no changes, as stdio is.
    assert [type(m) for m in setup.service.server.middleware] == stock
    register(monkeypatch)
    assert [type(m) for m in service_of(setup).server.middleware] == stock


@pytest.mark.parametrize("actions", ["none", "shipped", "fixture"])
async def test_a_read_call_that_carries_a_request_state_is_answered_as_ever(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, actions: str
) -> None:
    """With no action, and beside one: the SDK's own seal would refuse such a call."""
    if actions != "shipped":
        register(monkeypatch, *([action()] if actions == "fixture" else []))
    setup, token = made(tmp_path)
    service = service_of(setup)
    assert any(isinstance(m, StateSeal) for m in service.server.middleware) is (actions != "none")
    app = HttpApp(service.server, lambda: setup.load(), None, setup.db)
    headers = {
        "authorization": f"Bearer {token}",
        "accept": "application/json, text/event-stream",
        "content-type": "application/json",
    }
    modern_meta = {
        "io.modelcontextprotocol/protocolVersion": "2026-07-28",
        "io.modelcontextprotocol/clientCapabilities": {},
    }
    state: dict[str, Any] = {"requestState": "made-up", "inputResponses": {}}
    call = {"name": "stack_health", "arguments": {}}

    async with (
        app.lifespan(),
        httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://localhost:9797"
        ) as c,
    ):
        modern = await c.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {**call, **state, "_meta": modern_meta},
            },
            headers={
                **headers,
                "mcp-protocol-version": "2026-07-28",
                "mcp-method": "tools/call",
                "mcp-name": "stack_health",
            },
        )
        first = await c.post(
            "/mcp",
            json={
                "jsonrpc": "2.0",
                "id": 1,
                "method": "initialize",
                "params": {
                    "protocolVersion": "2025-11-25",
                    "capabilities": {},
                    "clientInfo": {"name": "test", "version": "1"},
                },
            },
            headers=headers,
        )
        session = {**headers, "mcp-session-id": first.headers["mcp-session-id"]}
        await c.post(
            "/mcp", json={"jsonrpc": "2.0", "method": "notifications/initialized"}, headers=session
        )
        legacy = await c.post(
            "/mcp",
            json={"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {**call, **state}},
            headers=session,
        )
    for response in (modern, legacy):
        assert response.status_code == 200, response.text
        assert '"structuredContent"' in response.text
        assert '"error"' not in response.text[:60]


@pytest.mark.parametrize("name", [None, 3, ["fakearr_set_flag"]])
async def test_the_seal_passes_on_what_is_not_the_call_of_an_action(name: object) -> None:
    seal = StateSeal(
        {"fakearr_set_flag"},
        lambda ctx: "t",
        offered=lambda ctx, action: True,
        preview_seconds=lambda: 300,
    )

    class Ctx:
        def __init__(self) -> None:
            self.method = "tools/call"
            self.params = {"name": name, "requestState": "x"}

    passed: list[object] = []

    async def call_next(ctx: Any) -> types.CallToolResult:
        passed.append(ctx)
        return types.CallToolResult(content=[])

    ctx = Ctx()
    await seal(ctx, call_next)  # type: ignore[arg-type]
    assert passed == [ctx]


@pytest.mark.parametrize("offered", [True, False])
async def test_the_call_handler_gets_no_state_it_should_not(offered: bool) -> None:
    """Not offered: the state goes off unread. Offered and refused: it goes off, and the mark
    stands while the handler runs and no longer."""
    seal = StateSeal(
        {"fakearr_set_flag"},
        lambda ctx: "t",
        offered=lambda ctx, action: offered,
        preview_seconds=lambda: 300,
    )

    @dataclass
    class Ctx:
        params: dict[str, Any]
        method: str = "tools/call"

    handled: list[tuple[dict[str, Any], bool]] = []

    async def call_next(ctx: Any) -> types.CallToolResult:
        handled.append((ctx.params, state_refused()))
        return types.CallToolResult(content=[])

    ctx = Ctx({"name": "fakearr_set_flag", "arguments": {}, "requestState": "v1.junk"})
    await seal(ctx, call_next)  # type: ignore[arg-type]
    assert handled == [({"name": "fakearr_set_flag", "arguments": {}}, offered)]
    assert not state_refused()


def test_the_seal_is_installed_once_and_only_beside_an_action(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    setup, _ = made(tmp_path)
    stock = [type(m) for m in Server("x").middleware]
    register(monkeypatch)
    assert [type(m) for m in service_of(setup).server.middleware] == stock

    register(monkeypatch, action())
    service = service_of(setup)
    # Beside an action: what chooses the instructions, and the seal.
    before = list(service.server.middleware)
    assert [type(m) for m in before[:-2]] == stock
    assert isinstance(before[-1], StateSeal)
    with pytest.raises(RuntimeError, match="sealed already"):
        service.seal_state(offered=lambda ctx, name: True, preview_seconds=lambda: 300)
    assert service.server.middleware == before


@pytest.mark.parametrize("missing", ["offered", "preview_seconds"])
def test_the_seal_has_no_default_for_what_the_harness_decides(missing: str) -> None:
    given: dict[str, Any] = {
        "offered": lambda ctx, name: True,
        "preview_seconds": lambda: 300,
    }
    del given[missing]
    with pytest.raises(TypeError, match=missing):
        StateSeal({"a"}, lambda ctx: "t", **given)


def test_a_folder_that_differs_only_in_its_kind_of_bracket_is_left_out() -> None:
    made = Plan(Target("tvdb:1", "A <made-up> series", "A \uff1cmade-up\uff1e series"), (), {})
    text = prompt(made)
    assert "Folder:" not in text
    assert "Id <<tvdb:1>>." in text
