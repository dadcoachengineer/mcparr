"""The web interface's list of the kinds that get a number is the server's list (#535): Activity
links a marker to Lookup, and Lookup's help names the kinds, both from ``ui/src/markers.ts``."""

from __future__ import annotations

import re
from pathlib import Path

from mcparr.safety import markers

UI = Path(__file__).parent.parent / "ui" / "src"


def test_the_pages_take_the_kinds_from_one_file_that_is_the_servers_list() -> None:
    source = (UI / "markers.ts").read_text(encoding="utf-8")
    found = re.search(r"MARKER_KINDS = \[([^\]]*)\] as const", source)
    assert found is not None
    assert tuple(re.findall(r'"([A-Z]+)"', found.group(1))) == markers.KINDS


def test_no_page_writes_the_list_again() -> None:
    for page in (UI / "pages").glob("*.tsx"):
        text = page.read_text(encoding="utf-8")
        assert "REDACTED-(?:" not in text, page.name
        assert "TRACKER" not in text, page.name
