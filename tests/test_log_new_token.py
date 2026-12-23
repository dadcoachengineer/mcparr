"""A token that a login gives during a tool call or a Test is masked in the log lines of that call
(#134, #333): a library's record of a failure can carry the header it sent."""

from __future__ import annotations

import contextlib
import io
import json
import logging
import weakref
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
import yaml
from held_log import redact_for_log
from mcp import Client
from test_web_instances import Site

from mcparr.applog import configure_logging
from mcparr.cli import tool_names
from mcparr.credentials import open_credential_file
from mcparr.db import Database
from mcparr.health import Health
from mcparr.kinds.npm import NPM
from mcparr.runtime import load_runtime
from mcparr.safety.redact import HeldSecrets, holding, holding_for_log
from mcparr.service import McpService

pytestmark = pytest.mark.anyio

URL = "http://192.0.2.10:81"
ENV = {"NPM_USER": "reader@example.com", "NPM_PASS": "fake-password-0000"}
# A shape no pass knows: letters and dots, short, no digits, and no ``Bearer`` before it in the
# text. Only the held set hides it, so a record masked whole cannot stand in for the fix.
TOKEN = "fake.session.value"
SENTENCE = "cannot read answer for"
KINDS = {"npm": NPM}
INSTANCE = {
    "kind": "npm",
    "name": "proxy",
    "url": URL,
    "credential": {"username": {"env": "NPM_USER"}, "password": {"env": "NPM_PASS"}},
}


def read_fails(request: httpx.Request) -> httpx.Response:
    """NPM's login answers; the read after it raises with the header it carried in its text."""
    if request.url.path == "/api/tokens":
        return httpx.Response(200, json={"token": TOKEN, "expires": "2099-01-01T00:00:00.000Z"})
    # The header's value, as a library may write it without the scheme word that shapes find.
    sent = request.headers["authorization"].split()[-1]
    failure = RuntimeError(f"{SENTENCE} {sent} on {request.method} {request.url.path}")
    # A library records the failure where it happens, inside the call, with its traceback.
    try:
        raise failure
    except RuntimeError:
        logging.getLogger("httpx").exception("request failed")
    raise failure


@contextlib.contextmanager
def own_log(db: Any) -> Iterator[io.StringIO]:
    stream = io.StringIO()
    configure_logging(db, process="server", level="info", stdio=False, stream=stream)
    try:
        yield stream
    finally:
        for logger in (logging.getLogger("mcparr"), logging.getLogger()):
            for handler in list(logger.handlers):
                logger.removeHandler(handler)
                handler.close()


def logged(db: Any, stream: io.StringIO) -> str:
    rows = "\n".join(row.message for row in db.logs_after())
    return rows + stream.getvalue()


async def test_the_log_of_a_tool_call_masks_a_token_the_call_logged_in_for(
    tmp_path: Path,
) -> None:
    (tmp_path / "config.yaml").write_text(
        yaml.safe_dump(json.loads(json.dumps({"instances": [INSTANCE]}))), encoding="utf-8"
    )
    open_credential_file(tmp_path, create=True)
    runtime = load_runtime(
        tmp_path,
        kinds={k: v.schema for k, v in KINDS.items()},
        tools=tool_names(KINDS),
        env=ENV,
        create_credentials=True,
    )
    db = Database(tmp_path / "mcparr.db")
    for name in ENV:
        db.confirm_binding(f"env:{name}", URL)
    service = McpService(
        runtime=runtime,
        kinds=KINDS,
        db=db,
        health=Health(),
        transport=httpx.MockTransport(read_fails),
    )
    with own_log(db) as stream:
        async with Client(service.server, mode="legacy") as c:
            result = await c.call_tool("npm_status", {})
        assert result.is_error
        text = logged(db, stream)
    # The rest of the line shows, so a record masked whole fails this too.
    assert f"{SENTENCE} [REDACTED] on GET /api/" in text, text
    assert TOKEN not in text
    assert TOKEN in service._held.values


async def test_the_log_of_a_test_masks_a_token_the_test_logged_in_for(tmp_path: Path) -> None:
    site = Site(tmp_path, kinds=KINDS)
    # As the server wires it: the Test and the tools share one store of sessions, and a token that
    # is kept there is held by the process's log at once.
    service = McpService(runtime=site.runtime(), kinds=KINDS, db=site.db, health=Health())
    site.state.login_locks = service.login_locks
    site.state.transport = httpx.MockTransport(read_fails)
    instance = {
        "kind": "npm",
        "name": "proxy",
        "url": URL,
        "credential": {
            "username": {"source": "stored", "value": ENV["NPM_USER"]},
            "password": {"source": "stored", "value": ENV["NPM_PASS"]},
        },
        "options": {},
    }
    with own_log(site.db) as stream:
        async with site.client() as c:
            result = await c.post("/api/v1/instances/test", json={"instance": instance})
        assert result.status_code == 200, result.text
        text = logged(site.db, stream)
    assert f"{SENTENCE} [REDACTED] on GET /api/" in text, text
    assert TOKEN not in text


def test_the_call_s_values_and_the_process_s_are_held_together_for_the_log() -> None:
    from mcparr.safety import redact

    call, process = HeldSecrets(["call-value-0001"]), HeldSecrets(["process-value-0002"])
    redact.hold_for_process(process)
    try:
        with holding(call), holding_for_log():
            line = redact_for_log("a call-value-0001 and a process-value-0002")
        assert "call-value-0001" not in line
        assert "process-value-0002" not in line
    finally:
        redact.hold_for_process(HeldSecrets(()))


def test_a_name_kept_apart_as_a_user_name_stays_so_only_where_every_set_has_it_so() -> None:
    from mcparr.safety import redact

    call = HeldSecrets(["fakeuser01", "other-value-0003"], user_names=["fakeuser01"])
    process = HeldSecrets(["fakeuser01", "process-value-0002"])
    both = redact._both(call, process)
    assert both.user_names == frozenset()
    process = HeldSecrets(["process-value-0002"], user_names=["process-value-0002"])
    assert redact._both(call, process).user_names == {"fakeuser01", "process-value-0002"}


def test_the_union_for_a_call_is_made_once_for_every_record_it_writes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mcparr.safety import redact

    made: list[int] = []
    real = redact._both

    def counting(call: HeldSecrets, process: HeldSecrets) -> HeldSecrets:
        made.append(1)
        return real(call, process)

    monkeypatch.setattr(redact, "_both", counting)
    call, process = HeldSecrets(["call-value-0001"]), HeldSecrets(["process-value-0002"])
    redact.hold_for_process(process)
    try:
        with holding(call):
            for _ in range(5):
                with holding_for_log():
                    assert "process-value-0002" not in redact_for_log("x process-value-0002")
            assert made == [1]
            changed = HeldSecrets(["process-value-0002", "login-token-0004"])
            redact.hold_for_process(changed)
            with holding_for_log():
                assert "login-token-0004" not in redact_for_log("y login-token-0004")
            assert made == [1, 1]
    finally:
        redact.hold_for_process(HeldSecrets(()))


def test_a_set_is_not_kept_alive_by_the_log_after_its_call_ends() -> None:
    import gc

    from mcparr.safety import redact

    call, process = HeldSecrets(["call-value-0001"]), HeldSecrets(["process-value-0002"])
    redact.hold_for_process(process)
    try:
        with holding(call):
            with holding_for_log():
                pass
            # The call goes on while the process's values are replaced (a reload): the set
            # that was replaced is not kept for the call's sake.
            old = weakref.ref(process)
            redact.hold_for_process(HeldSecrets(()))
            del process
            gc.collect()
            assert old() is None
        refs = [weakref.ref(call)]
        del call
        gc.collect()
        assert refs[0]() is None
    finally:
        redact.hold_for_process(HeldSecrets(()))


def test_a_value_the_call_holds_as_a_credential_is_not_a_user_name_in_the_union() -> None:
    from mcparr.safety import redact

    call = HeldSecrets(["fakeuser01"])
    process = HeldSecrets(["fakeuser01"], user_names=["fakeuser01"])
    assert redact._both(call, process).user_names == frozenset()


def test_a_user_name_a_call_logs_is_noted_on_the_call_s_own_set() -> None:
    """The health message about user names (#300) reads the call's set: a record written in the
    call is masked with the call's values and the process's together (the process holds a token
    more, which the call does not), and what that finds must be noted on the call's set, or the
    message goes quiet."""
    from mcparr.safety import redact

    call = HeldSecrets(["fakeuser01"], watch=["fakeuser01"])
    process = HeldSecrets(["fakeuser01", "login-token-0004"], watch=["fakeuser01"])
    redact.hold_for_process(process)
    try:
        with holding(call), holding_for_log():
            assert redact._held_together(call, process) is not None
            assert "fakeuser01" not in redact_for_log("log x fakeuser01 y")
            assert call.seen == set()
        assert call.seen == {"fakeuser01"}
    finally:
        redact.hold_for_process(HeldSecrets(()))
