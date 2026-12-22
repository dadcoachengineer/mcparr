"""One side of ``compare_masking.py``: runs in a process of its own, with only the source of the
side it measures on the path (``PYTHONPATH``), so it works on any version that has the functions.

    masking_side.py run JOBS OUT    the jobs through redact(), text(), message() and the masker path
    masking_side.py time PART N     the seconds the functions take on PART repeated N times
"""

from __future__ import annotations

import contextlib
import importlib
import inspect
import json
import sys
import time
from collections.abc import Callable
from contextlib import nullcontext
from functools import partial
from pathlib import Path
from typing import Any

FUNCTIONS = ("redact", "text", "message", "masker")


def run(jobs_path: str, out_path: str) -> None:
    """Run the jobs (``{"configs": ..., "texts": [[text, config], ...]}``) through the functions
    of the ``mcparr`` on the path; write ``{"results": [{function: output or None}], "errors": n}``.
    A function the version lacks, or one that raises, gives None (the raising ones are counted)."""
    from mcparr.kinds.common import message, text
    from mcparr.safety.redact import HeldSecrets, holding, redact

    masker: Any = None
    with contextlib.suppress(ImportError):  # the base may have no masker
        masker = importlib.import_module("mcparr.safety.masker")
    masks = masker is not None and "declared" in inspect.signature(text).parameters
    spec = json.loads(Path(jobs_path).read_text("utf-8"))
    results: list[dict[str, str | None]] = []
    errors = 0
    for line, config in spec["texts"]:
        held = spec["configs"][config]
        users = [v for v, kind in held.items() if kind == "user_name"]
        # A fresh held set for each text, so no text depends on another.
        try:
            secrets = HeldSecrets(list(held), user_names=users) if held else None
        except TypeError:  # an older version has no user names
            secrets = HeldSecrets(list(held)) if held else None
        calls: dict[str, Callable[[], str | None]] = {
            "redact": partial(redact, line),
            "text": partial(text, "tool", "field", line),
            "message": partial(message, "tool", "field", line),
        }
        if masks:
            literals = tuple(masker.Literal(v, masker.Category(k)) for v, k in held.items())
            calls["masker"] = partial(
                text, "tool", "field", line, declared=masker.Declared(literals)
            )
        out: dict[str, str | None] = dict.fromkeys(FUNCTIONS)
        with holding(secrets) if secrets is not None else nullcontext():
            for name, call in calls.items():
                try:
                    out[name] = call()
                except Exception:  # noqa: BLE001 - counted, and the text is not judged
                    errors += 1
        results.append(out)
    Path(out_path).write_text(json.dumps({"results": results, "errors": errors}), "utf-8")


def measure(part: str, count: int) -> None:
    """Write the seconds ``redact()`` and ``text()`` take on ``part * count`` (the best of two)."""
    from mcparr.kinds.common import text
    from mcparr.safety.redact import redact

    line = part * count
    best = 1e9
    for _ in range(2):
        start = time.perf_counter()
        redact(line, max_length=len(line) + 1)
        text("tool", "field", line)
        best = min(best, time.perf_counter() - start)
    sys.stdout.write(json.dumps(best))


if __name__ == "__main__":
    command, *arguments = sys.argv[1:]
    if command == "run":
        run(*arguments)
    else:
        measure(arguments[0], int(arguments[1]))
