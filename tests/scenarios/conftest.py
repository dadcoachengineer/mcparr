"""The one read of the whole made-up stack that several tests share.

Reading every tool of the survey worlds is the longest read of the folder (about eight seconds).
Under ``pytest -n`` each worker would do it for itself, so the first one writes the answers to a
file in the shared temporary folder, under a lock, and the others read the file.
"""

from __future__ import annotations

import fcntl
import json
import os
from pathlib import Path
from typing import Any

import pytest

from scenarios.discover import merged, survey_worlds

type Survey = tuple[dict[str, list[dict[str, Any]]], set[str], list[str]]


@pytest.fixture(scope="session")
def surveyed_all(tmp_path_factory: pytest.TempPathFactory) -> Survey:
    """``discover.merged`` of the survey worlds: the answers, the tools answered, and all tools."""
    base = tmp_path_factory.getbasetemp()
    shared = base.parent if os.environ.get("PYTEST_XDIST_WORKER") else base
    target = Path(shared) / "scenarios-survey.json"
    with (Path(shared) / "scenarios-survey.lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        try:
            if not target.exists():
                answers, answered, offered = merged(survey_worlds())
                target.write_text(
                    json.dumps(
                        {"answers": answers, "answered": sorted(answered), "offered": offered}
                    ),
                    encoding="utf-8",
                )
        finally:
            fcntl.flock(lock, fcntl.LOCK_UN)
    found = json.loads(target.read_text(encoding="utf-8"))
    return found["answers"], set(found["answered"]), found["offered"]
