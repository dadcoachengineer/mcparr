"""A list that can be cut can be read on, or says why not (#574).

Every tool with a list is in one of three places:

* it reads on (``pages_by`` is ``offset`` or ``cursor``, with the argument to do it);
* it is in :data:`REACHED_ANOTHER_WAY`, with the reason its list needs no reading on, and a check
  that the reason holds: the list cannot be cut at its largest, or another argument reaches every
  entry, or the tool says how many it leaves out and has no size to ask for;
* it is in :data:`NOT_YET`: a list that can be cut and has no way on. Each is a gap, named, and the
  test fails when one is fixed, so that the list only gets shorter.

A tool with a list that is in none of them fails here: a new tool must read on, or give its reason.
"""

from __future__ import annotations

from typing import Any

import pytest
import test_answers_that_fit as fits

from mcparr.service import MAX_RESULT_BYTES, _answer_size
from mcparr.tools.fit import fit, read_on_note
from mcparr.tools.registry import ToolOutput

LISTED = fits.LISTED

# Why a list needs no reading on: ``window`` (an argument moves a window over it, so each part can
# be asked for), ``one`` (an argument picks one entry, and the list is of the entries a text
# matches), ``bounded`` (its limit is so low that the largest answer fits), ``few`` (the app has a
# handful of these and the tool has no size to ask for), ``handful`` (the same, in the judgment of
# the author and not measured, for a tool that does take a ``limit``), ``counted`` (the tool keeps
# its own cap and says how many it leaves out).
REACHED_ANOTHER_WAY: dict[str, tuple[str, str]] = {
    "sonarr_calendar": ("window", "days_back and days_ahead move the window over the days"),
    "radarr_calendar": ("window", "days_back and days_ahead move the window over the days"),
    "lidarr_calendar": ("window", "days_back and days_ahead move the window over the days"),
    "sonarr_item": ("one", "id picks the one series that a title matches"),
    "radarr_item": ("one", "id picks the one movie that a title matches"),
    "lidarr_item": ("one", "id picks the one artist or album that a name matches"),
    "tdarr_file": ("one", "file_path picks the one file that a name matches"),
    "plex_item": ("few", "the files (versions) of the one title asked for"),
    "jellyfin_item": ("few", "the files (versions) of the one title asked for"),
    "emby_item": ("few", "the files (versions) of the one title asked for"),
    "stack_find": ("bounded", "at most 10 matches are asked for"),
    "tdarr_failed": ("bounded", "at most 25 files are asked for"),
    "stack_health": ("counted", "instances not shown are named, with the tool that reads them"),
    "qbittorrent_categories": ("counted", "at most 200 categories, `categories_not_shown` says"),
    "docker_container": ("few", "the last 3 health checks of one container"),
    "qbitmanage_last_run": ("few", "the counts of one run of one tool"),
    "bazarr_status": ("few", "Bazarr's own health items"),
    "sonarr_status": ("few", "an app's own health items, 5 shown and the rest counted"),
    "radarr_status": ("few", "an app's own health items, 5 shown and the rest counted"),
    "lidarr_status": ("few", "an app's own health items, 5 shown and the rest counted"),
    "prowlarr_status": ("few", "an app's own health items, 5 shown and the rest counted"),
    "sonarr_storage": ("few", "the disks an app lists: a handful"),
    "radarr_storage": ("few", "the disks an app lists: a handful"),
    "lidarr_storage": ("few", "the disks an app lists: a handful"),
    "nzbget_transfer": ("few", "the news servers an installation uses: a handful"),
    "sabnzbd_status": ("few", "the news servers an installation uses: a handful"),
    "sabnzbd_transfer": ("few", "the news servers an installation uses: a handful"),
    "tracearr_status": ("few", "the media servers one Tracearr watches: a handful"),
    "plex_libraries": ("few", "a media server's libraries: a handful"),
    "jellyfin_libraries": ("few", "a media server's libraries: a handful"),
    "emby_libraries": ("few", "a media server's libraries: a handful"),
    "tautulli_libraries": ("handful", "Plex's libraries: a handful"),
    "plex_sessions": ("few", "one for each stream playing now"),
    "jellyfin_sessions": ("few", "one for each stream playing now"),
    "emby_sessions": ("few", "one for each stream playing now"),
    "tautulli_activity": ("few", "one for each stream playing now"),
    "tracearr_streams": ("few", "one for each stream playing now"),
    "tdarr_nodes": ("few", "the worker nodes of one Tdarr: a handful"),
    "tdarr_job": ("few", "the jobs running now on its nodes"),
    "tdarr_queue": ("few", "one entry for each library, with counts"),
    "tdarr_stats": ("few", "one entry for each library, with counts"),
    "jellyfin_tasks": ("handful", "the server's own scheduled tasks: about thirty"),
    "emby_tasks": ("handful", "the server's own scheduled tasks: about thirty"),
    "autobrr_irc": ("handful", "one network for each tracker the operator watches: a handful"),
    "deluge_categories": ("few", "the labels of the Label plugin: a handful, a longer list is cut"),
    "transmission_categories": ("few", "the distinct labels of the torrents, refused past a cap"),
    "nzbget_categories": ("few", "at most 200 names in use, and `truncated` says when more were"),
    "sabnzbd_categories": ("counted", "at most 500 names read, `left_unread` says how many more"),
    "kometa_last_run": ("counted", "at most 20 problems, `more_problems` says"),
    "recyclarr_last_run": ("counted", "at most 10 problems and a capped list of instances"),
}

# Lists that can be cut, and have no way on yet: each needs the app's own paging confirmed from its
# source, or a place to keep the rest. The test fails if one of these gets a way on: take it out.
NOT_YET: dict[str, str] = {
    "emby_collection": "`startIndex` of the items request is not allowed yet",
    "emby_collections": "`startIndex` of the items request is not allowed yet",
    "emby_recent": "`startIndex` of the items request is not allowed yet",
    "jellyfin_collection": "`startIndex` of the items request is not allowed yet",
    "jellyfin_collections": "`startIndex` of the items request is not allowed yet",
    "jellyfin_recent": "`startIndex` of the items request is not allowed yet",
    "plex_collection": "`X-Plex-Container-Start` is not allowed yet",
    "plex_collections": "`X-Plex-Container-Start` is not allowed yet",
    "plex_recent": "`X-Plex-Container-Start` is not allowed yet",
}


def list_of(model: type[ToolOutput]) -> str:
    """The field the server cuts (see :func:`test_answers_that_fit.cut_list`)."""
    return fits.cut_list(model)


def has_way_on(name: str) -> bool:
    inputs = fits.specs()[name].input_model
    if inputs.pages_by is None:
        return False
    return inputs.pages_by in {"offset", "cursor"} and (
        inputs.pages_by in inputs.model_fields or "cursor" in inputs.model_fields
    )


def limit_maximum(name: str) -> int | None:
    field = fits.specs()[name].input_model.model_fields.get("limit")
    if field is None:
        return None
    for meta in field.metadata:
        if hasattr(meta, "le"):
            return int(meta.le)
    return None


def rows_that_fit(name: str) -> int:
    """How many entries of the tool's list fit a client, in the made-up answer of the test of the
    size (``fits.STRING`` long texts, two items in each part)."""
    spec = fits.specs()[name]
    model = spec.output_model
    field = list_of(model)
    base = {
        n: fits.sample(f.annotation, 2, n) for n, f in model.model_fields.items() if n != "notes"
    }
    big = model.model_construct(**{**base, field: [base[field][0]] * 5000})
    got = fit(big, spec.input_model.model_construct(), _answer_size, MAX_RESULT_BYTES)
    return got.count if got is not None else 0


@pytest.fixture
def forty(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fits, "STRING", "x" * 40)


def test_every_tool_with_a_list_reads_on_or_gives_its_reason() -> None:
    lost = [
        name
        for name in LISTED
        if not has_way_on(name) and name not in REACHED_ANOTHER_WAY and name not in NOT_YET
    ]
    assert not lost, (
        f"{lost}: a list that can be cut needs an `offset` (see mcparr.kinds.servarr.OffsetInput) "
        "or a reason in REACHED_ANOTHER_WAY"
    )


def test_a_list_inside_a_sub_model_is_not_overlooked() -> None:
    """``lists_of`` sees the fields of an answer. A tool whose only lists are inside a sub-model
    (``last_run.problems``) is not in LISTED, so it must give its cap as its reason."""
    hidden = sorted(
        name
        for name, spec in fits.specs().items()
        if name not in LISTED and fits.nested_lists_of(spec.output_model)
    )
    unexplained = [n for n in hidden if n not in REACHED_ANOTHER_WAY]
    assert not unexplained, f"{unexplained}: give the cap that bounds the list, as the reason"
    assert {"kometa_last_run", "recyclarr_last_run"} <= set(hidden)


def test_no_tool_that_reads_on_is_still_listed_as_one_that_cannot() -> None:
    stale = [n for n in (*REACHED_ANOTHER_WAY, *NOT_YET) if has_way_on(n)]
    assert not stale, f"{stale} read on now: take them out of the lists"
    gone = [n for n in (*REACHED_ANOTHER_WAY, *NOT_YET) if n not in fits.specs()]
    assert not gone, f"{gone} are not tools: take them out of the lists"
    both = set(REACHED_ANOTHER_WAY) & set(NOT_YET)
    assert not both, f"{both} are in both lists"


@pytest.mark.parametrize("name", sorted(REACHED_ANOTHER_WAY))
def test_the_reason_a_list_needs_no_reading_on_holds(name: str) -> None:
    why, _ = REACHED_ANOTHER_WAY[name]
    spec = fits.specs()[name]
    inputs = spec.input_model
    if why in ("window", "one"):
        assert inputs.narrows, f"{name}: no argument narrows it"
        for argument in inputs.narrows:
            assert argument in inputs.model_fields, (name, argument)
    elif why == "bounded":
        biggest = limit_maximum(name)
        assert biggest is not None, f"{name}: no limit to bound it"
        model = spec.output_model
        field = list_of(model)
        base = {n: fits.sample(f.annotation, 2, n) for n, f in model.model_fields.items()}
        one = model.model_construct(**{**base, field: base[field][:1]})
        none = model.model_construct(**{**base, field: []})
        each = len(one.model_dump_json()) - len(none.model_dump_json())
        # With every text 150 characters long, the worst the tool's own sample makes.
        assert biggest * each <= MAX_RESULT_BYTES, f"{name}: {biggest} entries can be cut"
    elif why == "few":
        assert limit_maximum(name) is None, f"{name}: has a size to ask, so it is not `few`"
        assert "offset" not in inputs.model_fields
    elif why == "handful":
        assert limit_maximum(name) is not None, f"{name}: has no limit, so it is `few`"
    else:
        assert why == "counted", name


@pytest.mark.usefixtures("forty")
@pytest.mark.parametrize("name", sorted(NOT_YET))
def test_a_list_that_is_not_yet_read_on_can_really_be_cut(name: str) -> None:
    """The gap is real: its largest answer, with texts of 40 characters, is over what fits."""
    biggest = limit_maximum(name)
    assert biggest is not None, f"{name}: no limit, so it belongs under `few`"
    held = rows_that_fit(name)
    assert held < biggest, f"{name}: {biggest} entries fit ({held}), so it is not a gap"


def test_the_reasons_are_given_in_words() -> None:
    for name, (why, said) in REACHED_ANOTHER_WAY.items():
        assert why in {"window", "one", "bounded", "few", "handful", "counted"}, name
        assert len(said) > 10, name
    for name, said in NOT_YET.items():
        assert len(said) > 10, name


def test_the_list_of_gaps_only_gets_shorter() -> None:
    assert len(NOT_YET) <= 10, "a gap is to be closed, not added"


# --- every tool that reads on says how, whatever ended its page (#580) ------------------------

PAGED = sorted(n for n, s in fits.specs().items() if s.input_model.pages_by is not None)


def a_page(name: str, **update: Any) -> tuple[Any, Any]:
    """A made-up answer of the tool, and arguments that ask from offset 4."""
    spec = fits.specs()[name]
    model = spec.output_model
    output = fits.too_big(model, list_of(model)).model_copy(update=update)
    arguments = spec.input_model.model_construct(offset=4)
    return output, arguments


def test_there_are_tools_that_read_on() -> None:
    assert len(PAGED) >= 30, PAGED


@pytest.mark.parametrize("name", PAGED)
def test_a_page_that_is_not_the_last_names_the_next_one_and_the_last_names_none(name: str) -> None:
    model = fits.specs()[name].output_model
    fields = model.model_fields
    if fits.specs()[name].input_model.pages_by == "cursor":
        output, arguments = a_page(name, truncated=True, next_cursor="abc")
        assert "next_cursor" in (read_on_note(output, arguments) or "")
        output, arguments = a_page(name, truncated=False, next_cursor=None)
        assert read_on_note(output, arguments) is None
        return
    # A log's sample searched for nothing: a search may find no match on the next page (#585).
    more: dict[str, Any] = {
        "truncated": True,
        "returned": 2,
        "lines_searched": None,
        "searched": None,
    }
    last: dict[str, Any] = {
        "truncated": False,
        "returned": 2,
        "lines_searched": None,
        "searched": None,
    }
    if "next_offset" in fields:
        more["next_offset"], last["next_offset"] = 7, None
    assert "truncated" in fields or "next_offset" in fields, f"{name}: no way to tell"
    output, arguments = a_page(name, **{k: v for k, v in more.items() if k in fields})
    assert (
        read_on_note(output, arguments)
        == f"Ask with offset={7 if 'next_offset' in fields else 6} to read on."
    )
    output, arguments = a_page(name, **{k: v for k, v in last.items() if k in fields})
    assert read_on_note(output, arguments) is None
