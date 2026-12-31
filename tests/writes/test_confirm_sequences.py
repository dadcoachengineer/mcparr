"""Random sequences of previews, confirmations, repeats, faults, reloads and stops. After every
step: no code has sent more than one request, and the journal's last word on each change agrees
with what the app saw."""

from __future__ import annotations

import random
from collections import Counter
from pathlib import Path

import anyio
import httpx
import pytest

from writes.confirm_rig import SEND, confirmed, running, stored
from writes.preview_rig import ARGUMENTS, SWITCHES, Client, Rig, document, said
from writes.test_action_sonarr import SERIES_PATH, answer, cut

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


FREE = {**SWITCHES, "limits": {"cooldown_minutes": "off"}}
OFF = {**FREE, "enabled": False}
FAULTS = ["400", "500", "timeout", "drift", "read back", "unreachable", "plan", "changed"]
STEPS = ["preview", "confirm", "confirm", "repeat", "together", "fault", "off", "stop", "lease"]


class World:
    """The rig, the codes given out and what each call with one sent."""

    def __init__(self, rig: Rig) -> None:
        self.rig = rig
        self.codes: list[tuple[str, bool]] = []
        self.sent: Counter[str] = Counter()
        # The attempts whose request arrived at the app.
        self.arrived: list[str] = []
        self.fault: str | None = None

    def open_attempt(self) -> str:
        rows = self.rig.rows()
        ended = {r["attempt"] for r in rows if r["event"] == "settled"}
        [attempt] = [
            str(r["attempt"]) for r in rows if r["event"] == "sending" and r["attempt"] not in ended
        ]
        return attempt

    def arm(self) -> None:
        """Set up the next confirmation's app: record what arrives, and the chosen fault."""
        sonarr, fault = self.rig.sonarr, self.fault
        self.fault = None
        sonarr.faults.clear()
        sonarr.log.clear()
        sonarr.stores = True

        async def send(request: httpx.Request) -> httpx.Response:
            # The row is there before the request.
            self.arrived.append(self.open_attempt())
            match fault:
                case "400":
                    return httpx.Response(400, json={})
                case "500":
                    return httpx.Response(500, json={})
                case "timeout":
                    stored(self.rig, request)
                    raise httpx.ReadTimeout("fake", request=request)
                case "drift":
                    return httpx.Response(202, json=[sonarr.series])
                case _:
                    return stored(self.rig, request)

        sonarr.faults[SEND] = send
        match fault:
            case "read back":
                sonarr.faults[("GET", SERIES_PATH, 2)] = answer(500)
            case "unreachable":
                sonarr.faults[SEND] = cut(httpx.ConnectError)
            case "plan":
                sonarr.faults[("GET", SERIES_PATH, 1)] = answer(500)
            case "changed":
                sonarr.series["title"] += "."

    def check(self) -> None:
        rows = self.rig.rows()
        assert all(count <= 1 for count in self.sent.values()), self.sent
        assert len(self.arrived) == len(set(self.arrived))
        attempts = {str(r["attempt"]) for r in rows if r["event"] == "sending"}
        assert set(self.arrived) <= attempts
        for attempt in attempts:
            [end] = [r for r in rows if r["attempt"] == attempt and r["event"] == "settled"]
            outcome, detail = end["outcome"], str(end["detail"])
            if attempt in self.arrived:
                assert outcome in ("applied", "applied_unverified", "drift", "unknown") or (
                    outcome == "failed" and detail == "the app refused the change"
                ), (outcome, detail)
            else:
                assert outcome == "failed", (outcome, detail)
                assert detail.startswith("not sent: ")


async def confirm(world: World, c: Client, code: str, monitored: bool) -> None:
    before = len(world.arrived)
    result = await c.modern(confirmed(code, {**ARGUMENTS, "monitored": monitored}))
    new = len(world.arrived) - before
    world.sent[code] += new
    if "Nothing was sent" in said(result):
        assert new == 0, said(result)


async def step(world: World, c: Client, chosen: random.Random) -> str:
    rig = world.rig
    harness = rig.service.harness
    assert harness is not None
    what = chosen.choice(STEPS)
    match what:
        case "preview":
            rig.sonarr.faults.clear()
            monitored = not rig.sonarr.series["monitored"]
            result = await c.modern({**ARGUMENTS, "monitored": monitored})
            if not result["isError"] and "confirm_token" in result.get("structuredContent", {}):
                world.codes.append((result["structuredContent"]["confirm_token"], monitored))
        case "confirm" | "repeat" if world.codes:
            code = world.codes[-1] if what == "confirm" else chosen.choice(world.codes)
            world.arm()
            await confirm(world, c, *code)
        case "together" if world.codes:
            code = chosen.choice(world.codes[-3:])
            world.arm()
            before = len(world.arrived)
            again = confirmed(code[0], {**ARGUMENTS, "monitored": code[1]})
            async with anyio.create_task_group() as group:
                for _ in range(3):
                    group.start_soon(c.modern, again)
            world.sent[code[0]] += len(world.arrived) - before
        case "fault":
            world.fault = chosen.choice(FAULTS)
        case "off":
            rig.reload(document(OFF if chosen.random() < 0.5 else FREE))
        case "stop":
            rig.service._stopping = not rig.service._stopping
        case "lease":
            if harness.lease.held:
                harness.lease.release()
            else:
                assert harness.lease.acquire()
    return what


@pytest.mark.parametrize("seed", range(12))
async def test_no_sequence_sends_twice_or_records_less_than_happened(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, seed: int
) -> None:
    rig = Rig(tmp_path, monkeypatch, config=document(FREE))
    world = World(rig)
    chosen = random.Random(seed)  # noqa: S311 - a repeatable sequence
    done: list[str] = []
    async with running(rig, within=300) as c:  # 150 steps: six seconds or more, by load
        for _ in range(150):
            done.append(await step(world, c, chosen))
            world.check()
            # So that most steps find the server able to work.
            if chosen.random() < 0.4:
                rig.service._stopping = False
                rig.reload(document(FREE))
                assert rig.service.harness is not None
                if not rig.service.harness.lease.held:
                    assert rig.service.harness.lease.acquire()
    assert done
    assert len(world.arrived) > 1
    assert world.codes
