"""The field ``notes`` (#566): what it holds, in which order, and when it is absent."""

from __future__ import annotations

from mcparr.kinds.servarr import MAX_DISKS, Storage
from mcparr.tools.registry import ToolOutput

FIGURES = "Figures are what the app sees for the disk its folders are on"


def storage(*, truncated: bool) -> Storage:
    return Storage(
        instance="tv",
        disks=[],
        root_folders=[],
        root_folders_total=0,
        truncated=truncated,
        note=None,
    )


def test_the_figures_sentence_comes_before_the_one_about_what_is_cut() -> None:
    said = storage(truncated=True).own_notes()
    assert len(said) == 2
    assert said[0].startswith(FIGURES)
    assert said[1] == f"Only the first {MAX_DISKS} of each list are shown."
    lines = storage(truncated=True).text().split("\n")
    assert [line for line in lines if line in said] == said  # the text keeps the same order
    assert lines[-1] == said[1]


def test_an_answer_that_is_not_cut_has_one_sentence_only() -> None:
    assert [s[: len(FIGURES)] for s in storage(truncated=False).own_notes()] == [FIGURES]


def test_an_empty_list_of_notes_is_not_in_the_structured_part() -> None:
    class Plain(ToolOutput):
        def text(self) -> str:
            return "x"

    assert "notes" not in Plain().model_dump(mode="json")
    assert "notes" not in Plain(notes=[]).model_dump(mode="json")
    assert Plain(notes=["a sentence."]).model_dump(mode="json")["notes"] == ["a sentence."]
