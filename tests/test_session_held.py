"""A token a login gave is held: masked in every text and every log line, not only by the kind."""

from __future__ import annotations

from pathlib import Path

import pytest
from test_held_user_names import serve

from mcparr.outbound.login import Session
from mcparr.safety.redact import redact_for_log

pytestmark = pytest.mark.anyio

TOKEN = "fake-session-token-0000.fake-payload"


async def test_a_session_token_is_held_by_the_service_and_the_log(tmp_path: Path) -> None:
    service, _, _ = serve(tmp_path)
    before = service._held
    assert TOKEN not in before.values
    service.login_locks.sessions.put(
        ("digest", "http", "h", 1, ""), Session(f"Bearer {TOKEN}", 9e9)
    )
    held = service._held
    assert held is not before
    assert TOKEN in held.values
    assert TOKEN not in redact_for_log(f"error while sending {TOKEN} onward")


async def test_the_log_holds_a_token_the_moment_it_is_kept(tmp_path: Path) -> None:
    service, _, _ = serve(tmp_path)
    service.login_locks.sessions.put(
        ("digest", "http", "h", 1, ""), Session(f"Bearer {TOKEN}", 9e9)
    )
    # No tool call has read the held values since: the process's log already has the token.
    assert TOKEN not in redact_for_log(f"line {TOKEN}")
