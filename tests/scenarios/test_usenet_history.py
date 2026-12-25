"""What NZBGet's status of a finished job means, told apart: a good job and a failed one."""

from __future__ import annotations

from pathlib import Path

import pytest

from scenarios.harness import Stack
from scenarios.proof import FENCE
from scenarios.world import build_world, nzbget_history_filled

pytestmark = pytest.mark.anyio


async def test_a_finished_job_has_the_state_and_the_meaning_of_its_status(tmp_path: Path) -> None:
    stack = Stack.build(tmp_path, nzbget_history_filled(build_world()))
    reply = await stack.call("nzbget_history", limit=50)
    assert not reply.error, reply.text[:200]
    jobs = {FENCE.sub("", j["name"]): j for j in reply.data["items"]}
    good = jobs["Old.Show.S01.1080p.WEB-DL-EXAMPLE"]
    bad = jobs["Bad.Movie.2001.1080p.WEB-DL-EXAMPLE"]
    assert good["state"] == "SUCCESS/ALL"
    assert "every script succeeded" in good["state_meaning"]
    assert good["error"] is None, "a good job came with an error"
    assert bad["state"] == "FAILURE/HEALTH"
    assert bad["state_meaning"], "a failed job has no meaning for its status"
    assert bad["error"] == bad["state_meaning"], "a failed job's error is what its status means"
    assert good["state_meaning"] != bad["state_meaning"]
