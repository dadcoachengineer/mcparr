"""Many confirmations at once, and a journal that is held: confirmations wait in threads of their
own, a queued one is refused in time, and the end of a change is not given up."""

from __future__ import annotations

import copy
import json
import math
import threading
from collections.abc import Callable
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest

from mcparr.writes import journal as journal_module
from mcparr.writes.journal import Journal
from writes.confirm_rig import SEND, confirmed, events, previewed, running
from writes.preview_rig import SWITCHES, Rig, document, said
from writes.test_action_sonarr import SERIES, STATUS_PATH, FakeSonarr
from writes.test_tier_http import ask, message

pytestmark = pytest.mark.anyio


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


def many_series(monkeypatch: pytest.MonkeyPatch, count: int) -> None:
    """A Sonarr with ``count`` series, so that each confirmation has a target of its own."""
    series: dict[int, dict[str, Any]] = {
        n: {**copy.deepcopy(SERIES), "id": n, "tvdbId": 900000 + n} for n in range(7, 7 + count)
    }

    async def answering(self: FakeSonarr, request: httpx.Request) -> httpx.Response:
        self.log.append((request.method, request.url.path))
        if request.url.path == STATUS_PATH:
            return httpx.Response(200, json=self.status)
        if request.method == "PUT":
            body = json.loads(request.content)
            one = series[body["seriesIds"][0]]
            one["monitored"] = body["monitored"]
            return httpx.Response(202, json=[one])
        return httpx.Response(200, json=series[int(request.url.path.rsplit("/", 1)[1])])

    monkeypatch.setattr(FakeSonarr, "__call__", answering)


async def test_queued_confirmations_take_no_thread_of_the_other_calls_and_end_in_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(
        tmp_path,
        monkeypatch,
        config=document({**SWITCHES, "limits": {"cooldown_minutes": "off"}}),
    )
    harness = rig.service.harness
    assert harness is not None
    confirms = harness.confirms
    threads = int(confirms.pool.total_tokens)
    further = 2
    count = threads + further
    many_series(monkeypatch, count)
    append = Journal.append_sending
    send = confirms._send
    # Nothing here depends on how fast the machine is: each step waits for the one before it, and
    # the held rows are let go one at a time.
    let_go = threading.Semaphore(0)
    inside: list[bool] = []
    ran_out: list[bool] = []
    parked: list[anyio.CancelScope] = []
    into_the_queue = anyio.Event()

    def held(self: Journal, *args: Any, **kwargs: Any) -> int:
        inside.append(True)
        # Longer than the whole test may take.
        if not let_go.acquire(timeout=120):
            ran_out.append(True)
        return append(self, *args, **kwargs)

    async def parking(change: Any, client: Any, look: Any, patience: anyio.CancelScope) -> Any:
        """The further calls wait right before their row, with all they needed a thread for
        behind them. Their limit, if they have one, is then cut to what is left in the queue."""
        if len(parked) < further:
            parked.append(patience)
            await into_the_queue.wait()
            if math.isfinite(patience.deadline):
                patience.deadline = anyio.current_time() + 0.2
        return await send(change, client, look, patience)

    async def until(happened: Callable[[], bool], else_: str) -> None:
        with anyio.move_on_after(15):
            while not happened():
                await anyio.sleep(0.01)
        assert happened(), else_

    answers: list[str] = []

    async def answered(number: int, else_: str) -> None:
        await until(lambda: len(answers) == number, else_)

    async with running(rig) as c:
        codes = []
        for n in range(7, 7 + count):
            arguments = {"series_id": n, "tvdb_id": 900000 + n, "monitored": False}
            codes.append((await previewed(c, arguments=arguments), arguments))
        headers = await c.headers("local")
        monkeypatch.setattr(Journal, "append_sending", held)
        monkeypatch.setattr(confirms, "_send", parking)
        default = anyio.to_thread.current_default_thread_limiter()

        async def confirm(code: str, arguments: dict[str, Any]) -> None:
            answers.append(said(await c.modern(confirmed(code, arguments))))

        async with anyio.create_task_group() as group:
            try:
                for code, arguments in codes[:further]:
                    group.start_soon(confirm, code, arguments)
                await until(lambda: len(parked) == further, "the further calls did not get ready")
                for code, arguments in codes[further:]:
                    group.start_soon(confirm, code, arguments)
                await until(lambda: len(inside) == threads, "the first did not reach their rows")
                assert default.borrowed_tokens == 0
                assert confirms.pool.borrowed_tokens == threads
                # The ones no thread took are refused, while the others still wait.
                into_the_queue.set()
                await until(
                    lambda: len(answers) == further, "a queued confirmation was not refused"
                )
                assert default.borrowed_tokens == 0
                assert confirms.pool.borrowed_tokens == threads
                listed = message(await ask(c.http, headers, "tools/list"))
                unknown = await c.call({}, name="nothing_like_it")
                read = await c.call({}, name="stack_health")
                assert not ran_out, "a held confirmation stopped waiting and went on by itself"
                for done in range(1, threads + 1):
                    let_go.release()
                    await answered(further + done, "a held one did not end")
            finally:
                into_the_queue.set()
                let_go.release(count)
    assert not ran_out, "a held confirmation stopped waiting and went on by itself"
    assert listed["result"]["tools"]
    assert "no tool named" in said(unknown)
    assert read["isError"] is False
    busy = [text for text in answers if "MCParr is busy, so preview again." in text]
    assert len(busy) == count - threads
    assert all("Nothing was sent." in text for text in busy)
    assert len([text for text in answers if "The change was made." in text]) == threads
    assert len(rig.sonarr.writes) == threads


async def test_a_row_that_waits_behind_another_writer_is_refused_in_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    journal = rig.service.journal
    async with running(rig) as c:
        code = await previewed(c)
        append = journal.append_sending

        def behind(*args: Any, **kwargs: Any) -> int:
            # Short for this row only: what the call did before it had the usual wait.
            monkeypatch.setattr(journal_module, "LOCK_SECONDS", 0.05)
            with journal._lock:
                waiting = threading.Thread(target=trying, args=(args, kwargs))
                waiting.start()
                waiting.join(10)
                assert not waiting.is_alive(), "it waits for the lock without a limit"
            raise found[0]

        found: list[BaseException] = []

        def trying(args: Any, kwargs: Any) -> None:
            try:
                append(*args, **kwargs)
            except BaseException as error:  # noqa: BLE001 - handed to the caller above
                found.append(error)

        monkeypatch.setattr(journal, "append_sending", behind)
        result = await c.call(confirmed(code))
    assert rig.sonarr.writes == []
    assert "Not sent: the journal was busy, so preview again. Nothing was sent." in said(result)


async def test_the_end_of_a_change_waits_behind_another_writer_without_a_limit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    journal = rig.service.journal
    release = threading.Timer(0.5, lambda: journal._lock.release())

    async def holding(request: httpx.Request) -> httpx.Response:
        monkeypatch.setattr(journal_module, "LOCK_SECONDS", 0.05)
        # Taken by a thread that is not the writer's, and let go by the timer's.
        await anyio.to_thread.run_sync(journal._lock.acquire)
        release.start()
        rig.sonarr.series["monitored"] = False
        return httpx.Response(202, json=[rig.sonarr.series])

    async with running(rig) as c:
        rig.sonarr.faults[SEND] = holding
        result = await c.call(confirmed(await previewed(c)))
    release.join()
    assert "The change was made." in said(result)
    assert "does not hold the end" not in said(result)
    assert events(rig) == [("sending", None), ("settled", "applied")]


async def test_a_caller_does_not_wait_for_an_end_that_takes_long_and_the_end_is_written(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    rig = Rig(tmp_path, monkeypatch)
    harness = rig.service.harness
    assert harness is not None
    settle = Journal.settle
    release = threading.Event()

    borrowed: list[float] = []

    def slow(self: Journal, *args: Any, **kwargs: Any) -> bool:
        # The write is in a thread of the ends, and in none of the other calls'.
        borrowed.append(anyio.from_thread.run_sync(lambda: harness.ending.borrowed_tokens))
        release.wait(20)
        return settle(self, *args, **kwargs)

    harness.settler.patience = 0.1
    async with running(rig) as c:
        code = await previewed(c)
        monkeypatch.setattr(Journal, "settle", slow)
        with anyio.fail_after(10):
            result = await c.call(confirmed(code))
        assert said(result).endswith("The journal does not hold the end of this change yet.")
        assert harness.settler.pending == 1
        assert harness.ending.borrowed_tokens == 0
        release.set()
        await harness._retry_ends()
    assert borrowed[0] == 1
    assert harness.settler.pending == 0
    assert events(rig) == [("sending", None), ("settled", "applied")]
