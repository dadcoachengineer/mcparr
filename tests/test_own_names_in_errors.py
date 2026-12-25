"""The kind and the instance's name in the error of a failed request stay readable when a held
user name has the same text (#561, rest of #517). The reason after them, an app's words, and a
name that a caller sent are still masked. A held password that is the name hides it everywhere."""

from __future__ import annotations

import dataclasses
from pathlib import Path

import httpx
import markers_service as ms
import pytest
from hypothesis import given
from hypothesis import strategies as st
from safety.hyp_gen import tuned
from test_own_names_stay_readable import ask, serve

from mcparr.outbound.client import ServiceError
from mcparr.safety.redact import REDACTED, HeldSecrets, holding
from mcparr.service import _error_result, _own_spans, _service_error_spans

pytestmark = pytest.mark.anyio


def fail_with(service: object, error: Exception) -> None:
    """Make the tool ``fakearr_status`` raise ``error``."""
    tools = service.registry.tools  # type: ignore[attr-defined]
    spec = tools["fakearr_status"]

    async def run(*_: object, **__: object) -> object:
        raise error

    tools["fakearr_status"] = dataclasses.replace(spec, run=run)


@pytest.mark.parametrize("http", [True, False], ids=["http", "stdio"])
@pytest.mark.parametrize("user", ["fakearr", "main"], ids=["kind", "instance"])
async def test_an_unreachable_instance_names_its_kind_and_itself(
    tmp_path: Path, user: str, http: bool
) -> None:
    service, _ = serve(tmp_path, user)

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("refused")

    service._transport = httpx.MockTransport(refuse)
    result = await ask(service, "fakearr_status", {"instance": "main"}, http=http)
    assert result.is_error
    assert ms.text_of(result) == "fakearr_status: fakearr instance 'main': unreachable"


async def test_the_words_of_the_app_in_the_reason_stay_hidden(tmp_path: Path) -> None:
    service, _ = serve(tmp_path, "fakearr")
    fail_with(service, ServiceError("fakearr", "main", "login fakearr failed for main"))
    result = await ask(service, "fakearr_status", {"instance": "main"}, http=False)
    assert ms.text_of(result) == (
        f"fakearr_status: fakearr instance 'main': login {REDACTED} failed for main"
    )


async def test_the_instance_name_with_the_user_name_inside_the_reason_is_hidden_there(
    tmp_path: Path,
) -> None:
    service, _ = serve(tmp_path, "main")
    fail_with(service, ServiceError("fakearr", "main", "main said no"))
    result = await ask(service, "fakearr_status", {"instance": "main"}, http=False)
    assert ms.text_of(result) == f"fakearr_status: fakearr instance 'main': {REDACTED} said no"


async def test_a_password_that_is_the_name_hides_it_in_the_error(tmp_path: Path) -> None:
    service, _ = serve(tmp_path, "mediafake", password="main")
    fail_with(service, ServiceError("fakearr", "main", "unreachable"))
    result = await ask(service, "fakearr_status", {"instance": "main"}, http=False)
    assert ms.text_of(result) == f"fakearr_status: fakearr instance '{REDACTED}': unreachable"


async def test_a_name_that_the_caller_sent_stays_masked(tmp_path: Path) -> None:
    service, _ = serve(tmp_path, "fakearr")
    result = await ask(service, "fakearr_nothere", {}, http=False)
    assert ms.text_of(result) == f"no tool named '{REDACTED}_nothere' is offered"
    # An instance name that the caller sent, wrong or right, is theirs: the error says it only
    # where MCParr wrote it.
    result = await ask(service, "fakearr_status", {"instance": "fakearr"}, http=False)
    assert ms.text_of(result) == (f"fakearr_status: no enabled fakearr instance named '{REDACTED}'")


async def test_both_stand_side_by_side(tmp_path: Path) -> None:
    service, _ = serve(tmp_path, "main")
    result = await ask(service, "fakearr_status", {"instance": "nope"}, http=False)
    assert ms.text_of(result) == "fakearr_status: no enabled fakearr instance named 'nope'"
    fail_with(service, ServiceError("fakearr", "main", "login main failed"))
    result = await ask(service, "fakearr_status", {"instance": "main"}, http=False)
    assert ms.text_of(result) == (
        f"fakearr_status: fakearr instance 'main': login {REDACTED} failed"
    )


def test_a_message_that_is_not_of_the_form_has_no_own_names() -> None:
    error = ServiceError("fakearr", "ma'in", "unreachable")
    assert _service_error_spans(error) == ()
    plain = ServiceError("fakearr", "main", "x")
    assert _service_error_spans(plain) == ((0, 7), (18, 22))


_NAMES = ("main", "fakearr", "nzbget", "tv", "sab2")
_WORDS = ("failed", "login", "refused", "unreachable", "bad", "the", "app")


@tuned(300)
@given(
    kind=st.sampled_from(_NAMES),
    instance=st.sampled_from(_NAMES),
    user=st.sampled_from((*_NAMES, "jsmith")),
    password=st.sampled_from(("", *_NAMES, "Zq9xK2mP7vL4")),
    reason=st.lists(st.sampled_from((*_NAMES, *_WORDS, "jsmith", "Zq9xK2mP7vL4")), max_size=4),
)
def test_only_what_mcparr_writes_stays_readable_in_an_error(
    kind: str, instance: str, user: str, password: str, reason: list[str]
) -> None:
    """The kind and the instance's name show where the held value that matches is only a user name;
    they are hidden where a held password matches. The reason, an app's words, never shows a held
    value."""
    tool = "fakearr_status"
    words = " ".join(reason) or "unreachable"
    error = ServiceError(kind, instance, words)
    values = [user, *([password] if password else [])]
    held = HeldSecrets(values, watch=values, user_names=[] if user == password else [user])
    message = f"{tool}: {error}"
    spans = _service_error_spans(error)
    with holding(held):
        own = _own_spans(message, tool, held, spans) if spans else {}
        result = _error_result(message, held, "fakearr", tool=tool, cause="x", **own)
    shown = result.content[0].text  # type: ignore[union-attr]

    def name(word: str) -> str:
        return REDACTED if word == password or (word == user and user == password) else word

    front = f"{tool}: {name(kind)} instance '{name(instance)}': "
    assert shown.startswith(front), (shown, front)
    for value in values:
        assert value.casefold() not in shown[len(front) :].casefold(), (value, shown)
