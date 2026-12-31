"""``ui/src/problem.ts`` words some of the server's causes plainly by matching their text, so each
text it matches must still be one the server writes."""

from __future__ import annotations

from pathlib import Path

import pytest

from mcparr.tools.stack import NOT_THE_APPS

ROOT = Path(__file__).parent.parent
PAGE = (ROOT / "ui" / "src" / "problem.ts").read_text(encoding="utf-8")
SERVER = "".join(
    (ROOT / "src" / "mcparr" / path).read_text(encoding="utf-8")
    for path in ("outbound/client.py", "outbound/login.py", "tools/stack.py")
)


def test_the_page_holds_the_words_for_an_answer_that_is_not_the_apps() -> None:
    assert f'"{NOT_THE_APPS}"' in PAGE


@pytest.mark.parametrize(
    "words",
    [
        "the answer is not in the expected shape",
        "answer is not a JSON list",
        "unexpected login answer",
        "timed out",
        "unreachable",
        "response interrupted",
        "login rejected",
        "unexpected response",
        "request failed",
        "redirect refused",
    ],
)
def test_each_text_the_page_matches_is_one_the_server_writes(words: str) -> None:
    assert words in PAGE
    assert f'"{words}"' in SERVER
