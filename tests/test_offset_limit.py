"""A ``next_offset`` never names a value that the tool refuses as ``offset`` (#597), and a
Tautulli history of many thousand plays is read to its end."""

from __future__ import annotations

from dataclasses import replace
from pathlib import Path
from typing import Any

import httpx
import pytest
from kind_harness import call
from scenarios.apps import ALL_APPS
from scenarios.apps_base import ok
from scenarios.harness import Stack
from scenarios.world import build_world
from test_answers_that_fit import specs
from test_kind_tautulli import film, history_answers

from mcparr.kinds import tautulli as tt
from mcparr.kinds.tautulli import TAUTULLI
from mcparr.tools.fit import fit, hold_back
from mcparr.tools.registry import offset_top

pytestmark = pytest.mark.anyio

PLAYS = 30_000


def tools_with_the_field() -> list[str]:
    return sorted(
        name
        for name, spec in specs().items()
        if "next_offset" in spec.output_model.model_fields
        and offset_top(spec.input_model.model_construct()) is not None
    )


def test_some_tools_have_a_next_offset_and_a_limit() -> None:
    assert {"tautulli_history", "docker_logs"} <= set(tools_with_the_field())


@pytest.mark.parametrize("tool", tools_with_the_field())
def test_no_tool_names_a_next_offset_that_its_offset_refuses(tool: str) -> None:
    spec = specs()[tool]
    arguments = spec.input_model.model_construct()
    top = offset_top(arguments)
    assert top is not None
    beyond = spec.output_model.model_construct(next_offset=top + 1)
    held, said = hold_back(beyond, arguments)
    assert getattr(held, "next_offset") is None  # noqa: B009
    assert said is not None
    assert f"offset {top + 1}" in said
    assert f"takes {top} at most" in said
    inside = spec.output_model.model_construct(next_offset=top)
    assert hold_back(inside, arguments) == (inside, None)


def test_a_tool_without_the_field_or_the_limit_is_left_alone() -> None:
    arguments = specs()["tautulli_libraries"].input_model.model_construct()
    output = specs()["tautulli_libraries"].output_model.model_construct()
    assert hold_back(output, arguments) == (output, None)


def test_tautulli_takes_an_offset_as_far_as_the_history_goes() -> None:
    assert offset_top(tt.HistoryInput.model_construct()) == 1_000_000
    tt.HistoryInput.model_validate({"offset": 1_000_000})
    with pytest.raises(ValueError, match="less than or equal"):
        tt.HistoryInput.model_validate({"offset": 1_000_001})


async def _walk(arguments: dict[str, Any], rows: list[dict[str, Any]]) -> list[tt.History]:
    pages: list[tt.History] = []
    offset = 0
    for _ in range(200):
        output, _ctx = await call(
            TAUTULLI, "tautulli_history", history_answers(rows), {**arguments, "offset": offset}
        )
        assert isinstance(output, tt.History)
        pages.append(output)
        if output.next_offset is None:
            return pages
        assert output.next_offset > offset
        offset = output.next_offset
    raise AssertionError("the read did not end")


async def test_a_plain_history_of_30000_plays_is_read_to_the_end_once_each() -> None:
    rows = [film(n, title=f"Film {n}") for n in range(PLAYS)]
    pages = await _walk({"limit": 500}, rows)
    seen = [p.index for page in pages for p in page.items]
    assert seen == list(range(PLAYS))
    assert max(page.next_offset or 0 for page in pages) > 10_000


async def test_a_title_search_in_30000_plays_reaches_a_play_at_the_very_end() -> None:
    rows = [film(n, title=f"Film {n}") for n in range(PLAYS)]
    for n in (3, 12_000, 17_600, PLAYS - 1):
        rows[n] = film(n, title="Glass Meridian")
    pages = await _walk({"search": "meridian", "limit": 50}, rows)
    assert [p.index for page in pages for p in page.items] == [3, 12_000, 17_600, PLAYS - 1]
    assert len(pages) >= 4  # 30,000 plays are more than one call reads
    assert all((page.next_offset or 0) <= 1_000_000 for page in pages)
    assert pages[-1].next_offset is None
    assert "No play matched" not in " ".join(pages[-1].own_notes())


async def test_the_service_says_a_limit_is_a_limit_and_names_no_offset_it_refuses(
    tmp_path: Path,
) -> None:
    """A history that says it holds 2 million plays, read from the last offset the tool takes."""

    def serve(world: Any, request: httpx.Request) -> httpx.Response:
        start, length = int(request.url.params["start"]), int(request.url.params["length"])
        rows = [film(n, title=f"Film {n}") for n in range(start, start + length)]
        return ok(
            {
                "response": {
                    "result": "success",
                    "data": {"recordsFiltered": 2_000_000, "data": rows},
                }
            }
        )

    app = replace(ALL_APPS["tautulli"], serve=lambda world: lambda request: serve(world, request))
    stack = Stack.build(tmp_path, build_world(), apps={"tautulli": app})
    async with stack.session():
        reply = await stack.call("tautulli_history", offset=999_998, limit=5)
    assert not reply.error, reply.text[:300]
    assert reply.data["next_offset"] is None
    assert reply.data["truncated"] is True
    assert "offset takes 1000000 at most" in reply.text
    assert any("takes 1000000 at most" in n for n in reply.data["notes"])


async def test_a_page_cut_for_size_does_not_name_an_offset_beyond_the_limit() -> None:
    rows = [film(n, title=f"Film {n}") for n in range(40)]
    answers = history_answers(rows, total=2_000_000)
    output, _ = await call(TAUTULLI, "tautulli_history", answers, {"limit": 40, "offset": 0})
    assert isinstance(output, tt.History)
    # The same page, read as if it stood at the end of what offset takes.
    late = output.model_copy(update={"offset_read": 999_990})
    for play, place in zip(late.items, range(999_990, 1_000_030), strict=True):
        object.__setattr__(play, "index", place)
    arguments = tt.HistoryInput(offset=999_990, limit=40)
    fitted = fit(
        late, arguments, lambda _o, structured, note: len(str(structured)) + len(note), 9000
    )
    assert fitted is not None
    assert fitted.count < 40
    assert getattr(fitted.output, "next_offset") is None  # noqa: B009
    assert "takes 1000000 at most" in fitted.note
