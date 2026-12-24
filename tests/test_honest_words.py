"""What a tool says an answer does not cover (#533): the words an assistant reads, held in place."""

from __future__ import annotations

from kind_harness import tool

from mcparr.kinds.qbitmanage import QBITMANAGE
from mcparr.kinds.recyclarr import RECYCLARR
from mcparr.kinds.tracearr import TRACEARR
from mcparr.tools.stack import StackSources, stack_health_tool


def _stack_health() -> str:
    sources = StackSources(instances=tuple, kinds={}, messages=list, installed_version=lambda: None)
    return stack_health_tool(sources).description


def test_stack_health_says_what_it_covers_and_what_it_does_not() -> None:
    text = _stack_health()
    assert "covers reachability, version and those health checks only" in text
    for left_out in ("queues", "downloads", "history", "disk space", "scheduled jobs"):
        assert left_out in text.split("only:")[1].split("so ")[0]
    assert "does not say a download is moving" in text


def test_recyclarr_and_qbit_manage_say_their_schedule_is_not_known() -> None:
    for kind, name in ((RECYCLARR, "recyclarr_last_run"), (QBITMANAGE, "qbitmanage_last_run")):
        text = tool(kind, name).description
        assert "knows when it last ran and not when it should run" in text, name
        assert "late cannot be told from one that is not due" in text, name


def test_tracearr_history_says_a_search_by_id_leaves_out_unmatched_plays() -> None:
    text = tool(TRACEARR, "tracearr_history").description
    assert (
        "Asked by a TMDB, TVDB or IMDB id it leaves out the plays Tracearr could not match" in text
    )
    assert "a count by id can be too low" in text
    assert "rating_key with server_id" in text


def test_tracearr_history_says_it_answers_who_played_an_artist_and_not_an_album() -> None:
    text = tool(TRACEARR, "tracearr_history").description
    assert "who played an artist" in text
    assert "the album is not returned and cannot be filtered by" in text
