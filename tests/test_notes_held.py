"""A sentence in ``notes`` that holds a value MCParr must hide is cleaned, cut or not (#566).

No sentence holds such a value today and none ever may. The cut builds its ``notes`` anew from
``own_notes()`` after the last look for held values, so a test plants a held key in the sentences
of a fake tool, and reads both parts, over HTTP and over stdio. A value that an app reported and
the masker declares (an address) is not looked for at the end of a call, for any field: the
sentences hold none of those, which the sample test of ``test_answers_that_fit.py`` keeps.
"""

from __future__ import annotations

import json
from pathlib import Path

import markers_service as ms
import mcp_types as types
import pytest

from mcparr.tools import fit

pytestmark = pytest.mark.anyio

KEY = "fake-held-key-7q3x9z"


@pytest.fixture(autouse=True)
def planted(monkeypatch: pytest.MonkeyPatch) -> None:
    plain = ms.Items.text
    monkeypatch.setattr(ms.Items, "text", lambda self: "\n".join([plain(self), *self.own_notes()]))
    monkeypatch.setattr(
        ms.Items,
        "own_notes",
        lambda self: [f"Read with {KEY}."],
        raising=False,
    )


def seen(result: types.CallToolResult) -> str:
    return json.dumps(result.structured_content) + ms.text_of(result)


@pytest.mark.parametrize("http", [True, False])
@pytest.mark.parametrize("rows", [3, 260], ids=["uncut", "cut"])
async def test_a_held_value_in_a_sentence_is_not_returned(
    tmp_path: Path, http: bool, rows: int
) -> None:
    service = ms.make(tmp_path, key=KEY)
    case = ms.Case(
        texts=["x" * 290 + f"{n:03d}" for n in range(rows)],
        max_length=400,
    )
    result = await ms.call(service, case, http=http)
    assert not result.is_error
    assert result.structured_content is not None
    assert (len(result.structured_content["items"]) < rows) == (rows > 100)
    assert result.structured_content["notes"]  # the sentence is there, cleaned
    shown = seen(result)
    assert KEY not in shown


@pytest.mark.parametrize("http", [True, False])
async def test_a_held_value_in_the_sentence_of_a_cut_is_not_returned(
    tmp_path: Path, http: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(fit, "cut_note", lambda *args, **kwargs: f"Cut, see {KEY}.")
    service = ms.make(tmp_path, key=KEY)
    case = ms.Case(texts=["x" * 290 + f"{n:03d}" for n in range(260)], max_length=400)
    result = await ms.call(service, case, http=http)
    assert not result.is_error
    assert result.structured_content is not None
    assert result.structured_content["notes"][0].startswith("Cut, see ")
    assert "Cut, see " in ms.text_of(result)  # the sentence is in both parts, cleaned
    assert KEY not in seen(result)
