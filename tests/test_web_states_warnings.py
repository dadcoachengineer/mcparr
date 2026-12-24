"""What the apps say about themselves, in the states route (#450, #467): the same list and the
same function as ``stack_health``, one run for both pages, text and not markup."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

import anyio
import httpx
import pytest
from kind_harness import BASE_URL
from test_stack_health_warnings import STATUS, Context, check, health_of

from mcparr.config import EnvReference, Instance, ToolDefault, Tools
from mcparr.kinds import KINDS
from mcparr.tools import stack
from mcparr.web.states import StateBoard, unfenced

pytestmark = pytest.mark.anyio


def app(health: object, *, status: int = 200, delay: float = 0.0) -> Callable[..., Any]:
    async def answer(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/system/status"):
            return httpx.Response(status, json=STATUS)
        if request.url.path.endswith("/health"):
            if delay:
                await anyio.sleep(delay)
            if isinstance(health, int):
                return httpx.Response(health)
            return httpx.Response(200, json=health)
        return httpx.Response(404)

    return answer


def board(apps: dict[str, Callable[..., Any]]) -> tuple[StateBoard, Context]:
    context = Context(
        {name: KINDS["sonarr"] for name in apps},
        {name: a for name, a in apps.items()},
    )
    instances = [
        Instance(
            kind="sonarr", name=name, url=BASE_URL, credential={"api_key": EnvReference(env="K")}
        )
        for name in apps
    ]
    return StateBoard(lambda: instances, KINDS, lambda: context), context


async def test_the_warnings_are_stack_healths_own_and_shown_as_text() -> None:
    checks = [
        check("error", "Indexers <b>unavailable</b>: x@example.com", "IndexerCheck"),
        *[check("warning", f"Notice number {n}", f"Check{n}") for n in range(8)],
    ]
    states, _ = board({"tv": app(checks)})
    answer = await states.read()
    [row] = answer["instances"]
    assert row["state"] == "ok"
    warnings = answer["warnings"]
    # At most what stack_health shows, then one line for the rest.
    shown = [w for w in warnings if w["check"] != "more"]
    assert len(shown) == stack.MAX_REPORTED
    [more] = [w for w in warnings if w["check"] == "more"]
    assert more["more"] == "4"
    assert warnings[0]["severity"] == "error"
    assert warnings[0]["instance"] == "tv"
    assert warnings[0]["see"] == "sonarr_status"
    # The same text as stack_health's, without its fence; markup stays text, an address is masked.
    output, _ = await health_of({"tv": ("sonarr", app(checks))})
    assert output.instances[0].reported is not None
    theirs = output.instances[0].reported.items[0].message or ""
    assert warnings[0]["message"] == unfenced(theirs)
    assert "<b>unavailable</b>" in (warnings[0]["message"] or "")
    assert "x@example.com" not in (warnings[0]["message"] or "")
    assert "<<untrusted" not in (warnings[0]["message"] or "")


async def test_an_app_that_is_down_shows_no_list() -> None:
    states, _ = board({"tv": app([check("error", "bad")], status=500)})
    answer = await states.read()
    assert answer["instances"][0]["state"] == "error"
    assert answer["warnings"] == []


async def test_a_list_that_cannot_be_read_is_not_fully_checked() -> None:
    states, _ = board({"tv": app(500)})
    answer = await states.read()
    assert answer["instances"][0]["state"] == "ok"
    [warning] = answer["warnings"]
    assert warning["check"] == "its own warnings"
    assert "not fully checked" in (warning["message"] or "")


async def test_a_list_that_takes_too_long_gives_way_after_its_own_limit(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(stack, "WARNINGS_SECONDS", 0.1)
    states, _ = board({"tv": app([check("warning", "slow")], delay=5.0)})
    with anyio.fail_after(3):
        answer = await states.read()
    assert answer["complete"] is True
    assert answer["instances"][0]["state"] == "ok"
    assert [w["check"] for w in answer["warnings"]] == ["its own warnings"]


async def test_the_second_request_per_app_is_not_multiplied_by_askers_cache_or_refresh() -> None:
    states, context = board({"tv": app([check("warning", "x")]), "movies": app([])})
    # Two people at once: one run, so each app is asked once for its status and once for its list.
    await anyio.sleep(0)
    async with anyio.create_task_group() as group:
        group.start_soon(states.read)
        group.start_soon(states.read)
    assert sorted(context.paths) == ["/api/v3/health"] * 2 + ["/api/v3/system/status"] * 2
    # Inside the minute: nothing more. Refresh: one more run, and no more than one.
    await states.read()
    assert len(context.paths) == 4
    await states.read(refresh=True)
    assert len(context.paths) == 8


async def test_a_row_counts_every_report_of_the_app_not_only_the_ones_listed() -> None:
    checks = [check("error", "bad")] + [check("warning", f"w{n}", f"C{n}") for n in range(41)]
    states, _ = board({"tv": app(checks), "movies": app(500), "down": app([], status=500)})
    answer = await states.read()
    rows = {r["instance"]: r for r in answer["instances"]}
    assert rows["tv"]["reports"] == {"read": True, "errors": 1, "warnings": 41}
    # An unread list says so, and an app that is down has none.
    assert rows["movies"]["reports"] == {"read": False, "errors": 0, "warnings": 0}
    assert rows["down"]["reports"] is None


async def read_setup(tools: Tools) -> dict[str, Any]:
    context = Context({"socket": KINDS["docker"]}, {"socket": lambda _request: httpx.Response(200)})
    instances = [Instance(kind="docker", name="socket", url=BASE_URL)]
    return await StateBoard(lambda: instances, KINDS, lambda: context, tools=lambda: tools).read()


async def test_a_setup_note_comes_from_the_configuration_and_changes_no_state_or_warning() -> None:
    answer = await read_setup(Tools())
    assert answer["warnings"] == []
    [note] = answer["setup"]
    assert note["instance"] == "socket"
    assert (note["tool"], note["option"]) == ("docker_logs", "log_containers")
    assert "cannot be used until" in note["message"]
    off = await read_setup(Tools(overrides={"docker_logs": ToolDefault.DISABLED}))
    assert off["setup"] == []


async def test_the_apps_are_asked_at_once_not_one_after_another() -> None:
    """Each answer waits for the other app's request to have begun, so a run that goes one app
    after another never finishes."""
    began = {"tv": anyio.Event(), "movies": anyio.Event()}

    def meeting(me: str, other: str) -> Callable[..., Any]:
        async def answer(request: httpx.Request) -> httpx.Response:
            if request.url.path.endswith("/system/status"):
                began[me].set()
                await began[other].wait()
                return httpx.Response(200, json=STATUS)
            return httpx.Response(200, json=[])

        return answer

    states, _ = board({"tv": meeting("tv", "movies"), "movies": meeting("movies", "tv")})
    with anyio.fail_after(5):
        answer = await states.read()
    assert [row["state"] for row in answer["instances"]] == ["ok", "ok"]


async def test_an_apps_text_is_read_under_the_masking_the_stack_tool_reads_under() -> None:
    from contextlib import AbstractContextManager, contextmanager

    entered: list[str] = []

    @contextmanager
    def masking() -> Any:
        entered.append("in")
        yield
        entered.append("out")

    def make() -> AbstractContextManager[object]:
        return masking()

    context = Context({"tv": KINDS["sonarr"]}, {"tv": app([check("warning", "x")])})
    instances = [
        Instance(
            kind="sonarr", name="tv", url=BASE_URL, credential={"api_key": EnvReference(env="K")}
        )
    ]
    states = StateBoard(lambda: instances, KINDS, lambda: context, masking=make)
    await states.read()
    assert entered == ["in", "out"]


async def test_a_detail_is_masked_like_any_text_MCParr_logs(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async def probed(*_: Any, **__: Any) -> stack.ProbeResult:
        return stack.ProbeResult("error", detail="login as ann@example.com at 192.0.2.7 failed")

    monkeypatch.setattr("mcparr.web.states.probe_instance", probed)
    states, _ = board({"tv": app([])})
    answer = await states.read()
    detail = answer["instances"][0]["detail"]
    assert detail is not None
    assert "ann@example.com" not in detail
    assert "192.0.2.7" not in detail


async def test_a_changed_option_credential_source_or_held_value_asks_anew() -> None:
    held: dict[str, frozenset[str]] = {"tv": frozenset({"first-secret"})}
    base = Instance(
        kind="sonarr", name="tv", url=BASE_URL, credential={"api_key": EnvReference(env="K")}
    )
    current = [base]
    states = StateBoard(lambda: current, KINDS, lambda: Context({}, {}), held=lambda: held)
    before = states._signature(current)
    assert states._signature([base.model_copy()]) == before
    changed = {
        "option": base.model_copy(update={"options": {"folder": "/example/a"}}),
        "source": base.model_copy(update={"credential": {"api_key": EnvReference(env="OTHER")}}),
    }
    for name, instance in changed.items():
        assert states._signature([instance]) != before, name
    held["tv"] = frozenset({"second-secret"})
    assert states._signature([base]) != before
    # Nothing in it is a credential, or a plain hash of one.
    assert "second-secret" not in repr(states._signature([base]))


async def test_a_row_carries_the_friendly_name_masked_and_the_signature_follows_it() -> None:
    from mcparr.safety import redact

    redact.hold_for_process(redact.HeldSecrets(["held-secret-value"]))
    context = Context({"tv": KINDS["sonarr"]}, {"tv": app([])})
    named = Instance(
        kind="sonarr",
        name="tv",
        url=BASE_URL,
        friendly_name="Living room held-secret-value",
        credential={"api_key": EnvReference(env="K")},
    )
    plain = named.model_copy(update={"friendly_name": None})
    current = [named]
    states = StateBoard(lambda: current, KINDS, lambda: context)
    [row] = (await states.read())["instances"]
    assert row["label"] is not None
    assert row["label"].startswith("Living room ")
    assert "held-secret-value" not in row["label"]
    assert states._signature([named]) != states._signature([plain])
    [bare] = (await StateBoard(lambda: [plain], KINDS, lambda: context).read())["instances"]
    assert bare["label"] is None
