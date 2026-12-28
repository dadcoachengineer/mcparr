"""A test that needs a tag which is not there fails where ``CI`` is set, and is skipped with the
reason on a developer's machine."""

from __future__ import annotations

import pytest

from compat.releases import need_tag

MISSING = "0.0.0"
WHY = "the git tag v0.0.0 is not in this checkout"


def test_a_missing_tag_fails_in_ci(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("CI", "true")
    # A skip is caught too: let through, it would skip this test and nothing would be red.
    with pytest.raises((pytest.fail.Exception, pytest.skip.Exception), match=WHY) as raised:
        need_tag(MISSING)
    assert raised.type is pytest.fail.Exception


def test_a_missing_tag_is_skipped_elsewhere(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("CI", raising=False)
    with pytest.raises(pytest.skip.Exception, match=WHY):
        need_tag(MISSING)
