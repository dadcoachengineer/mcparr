"""What the three kinds that still run their own masking return, to compare with what the shared
masker returns once each moves (#333, steps 5 to 7: Tdarr, Docker, autobrr).

Each of ``masking_docker``, ``masking_tdarr`` and ``masking_autobrr`` has a ``rows()`` (what a kind
is asked, realistic and fake) and a ``returned(rows, scenario)`` (what the kind's own functions give
for each row). This file holds only what the three share: the held values of each scenario, and the
command that prints or writes what a checkout returns.

``python tests/masking_docker.py`` prints, as JSON, what this checkout returns for every row under
every scenario. ``--write`` writes the rows and the answers to the kind's snapshot: run it on a
checkout of main at ``COMMIT`` (the snapshot is what main gives), under two hash seeds that must
agree. ``--changes`` writes to ``kinds_<kind>_changes.json`` each answer where this checkout
differs from the snapshot, with the issue that explains it (:func:`why`). The branch that moves a
kind runs it, and each line it changes is one it must explain there.

Meeting ``masking_arr``: branch ``feat/issue-333-move-arr`` has the same shape for the arr family
(``held``, ``SCENARIOS``, ``--write``). When it is on main, ``held`` and ``SCENARIOS`` here are
replaced by its own, and ``cli`` stays for the three kinds, which call functions of a kind and not
``text()`` alone.
"""

from __future__ import annotations

import inspect
import json
import sys
from collections.abc import Callable
from pathlib import Path

from mcparr.safety.redact import HeldSecrets

HERE = Path(__file__).parent
DATA = HERE / "safety" / "data"
COMMIT = "edff057"
KEYS = ("fake-api-key-0000", "ab12cd34ef56ab12cd34ef56ab12cd34", "fake-password-0000")
SHORT = ("plex", "movies")
USER_NAMES = ("admin", "mcparr", "dashboard")
SCENARIOS = ("none", "keys", "short")

type Row = list[object]
type Answer = str | list[str] | None


# Lines with a login that main at ``COMMIT`` hides in part or shows, and that this branch's base
# hides whole: a password before an "@" with no scheme (#357), and a password that holds an "&"
# (#364). Each corpus puts them through its own kind's functions.
SCHEMELESS = (
    "dsn: user:hun$ter2x@irc.example.net failed",
    "connecting to app:hunter/2x@192.0.2.1:5432 failed",
    "-e DB=app:hunter2x!tail@db.example.com:5432/app",
    "redis connect user:hunter2x@localhost refused",
    "pull from admin:hunter2x@registry.example.net:5000/team/app failed: unauthorized",
    "postgres user:hunter2x@postgres:5432 refused",
)
AMPERSAND = (
    'GET /login?user=admin&password=Tr0ub&4dor3&next=/home HTTP/1.1" 401',
    "login failed: user=jdoe&password=p@ss&w0rd!&remember=1",
    "mount error: password=a&b&user=x rejected",
    "form body: username=admin&password=fake&pass&token=fake-token-0000&submit=Login",
    "DATABASE_URL=postgres://admin:pa&ss@db.example.net:5432/app?sslmode=require",
)
LOGINS = (*SCHEMELESS, *AMPERSAND)


# What a kind that has moved to the shared masker also changes, by the held values of a scenario:
# a key written as a percent escape, a JSON escape or an HTML reference, which main did not look
# for (keys, and short, which holds them too), and a short held word, which the masker hides as a
# whole word wherever it stands and in any case (short).
KEY_FORM = "a held key written as a percent, JSON or HTML escape, which main did not look for"
SHORT_WORD = "a held short password or user name, masked as a whole word in any case"
ESCAPES = ("%2D", "\\u002d", "&#45;")


def _texts(part: object) -> list[str]:
    if isinstance(part, str):
        return [part]
    if isinstance(part, list):
        return [text for item in part for text in _texts(item)]
    return []


def why(row: Row, scenario: str = "none", kind: str = "") -> str:
    """The issue that explains a row's difference from main, or ``"unexplained"``: the row holds one
    of the lines above, or a reason of the kind that moved: Docker's and autobrr's own, or, for
    Tdarr, a key in an escape or a held short word in the scenario that holds them."""
    for part in row:
        if part in SCHEMELESS:
            return "#357"
        if part in AMPERSAND or (isinstance(part, list) and any(p in AMPERSAND for p in part)):
            return "#364"
        if isinstance(part, list) and any(p in SCHEMELESS for p in part):
            return "#357"
    import masking_autobrr  # autobrr's own reasons (step 7); imported here, as it imports this file
    import masking_docker  # Docker's own reasons (step 6); imported here, as it imports this file

    if kind == "docker":
        return masking_docker.why(row) or "unexplained"
    if kind == "autobrr":
        return masking_autobrr.why(row) or "unexplained"
    texts = [text for part in row for text in _texts(part)]
    if kind == "tdarr" and scenario in ("keys", "short"):
        if any(e in text for text in texts for e in ESCAPES):
            return KEY_FORM
        words = (*SHORT, *USER_NAMES)
        if scenario == "short" and any(w in text.lower() for text in texts for w in words):
            return SHORT_WORD
    return "unexplained"


def snapshot_of(kind: str) -> Path:
    return DATA / f"kinds_{kind}_main_{COMMIT}.json"


def changes_of(kind: str) -> Path:
    return DATA / f"kinds_{kind}_changes.json"


def held(scenario: str) -> HeldSecrets:
    """The values a call holds under ``scenario``: none; long keys; also two short passwords that
    are words, and three user names (held as user names where this checkout can say so)."""
    if scenario == "none":
        return HeldSecrets(())
    if scenario == "keys":
        return HeldSecrets(KEYS)
    values = (*KEYS, *SHORT, *USER_NAMES)
    if "user_names" in inspect.signature(HeldSecrets).parameters:
        return HeldSecrets(values, watch=USER_NAMES, user_names=USER_NAMES)
    return HeldSecrets(values, watch=USER_NAMES)


def everything(
    rows: list[Row], returned: Callable[[list[Row], str], list[Answer]]
) -> dict[str, list[Answer]]:
    return {scenario: returned(rows, scenario) for scenario in SCENARIOS}


def cli(kind: str, rows: list[Row], returned: Callable[[list[Row], str], list[Answer]]) -> None:
    """Print what this checkout returns, or with ``--write`` write the snapshot of ``kind``."""
    now = everything(rows, returned)
    found = {"commit": COMMIT, "rows": rows, "returned": now}
    if "--changes" in sys.argv:
        main = json.loads(snapshot_of(kind).read_text(encoding="utf-8"))["returned"]
        listed = [
            {"scenario": s, "row": i, "now": answer, "why": why(rows[i], s, kind)}
            for s in SCENARIOS
            for i, (then, answer) in enumerate(zip(main[s], now[s], strict=True))
            if then != answer
        ]
        changes_of(kind).write_text(
            json.dumps(listed, ensure_ascii=False, indent=1) + "\n", "utf-8"
        )
    elif "--write" in sys.argv:
        snapshot_of(kind).write_text(json.dumps(found, ensure_ascii=False) + "\n", encoding="utf-8")
    else:
        sys.stdout.write(json.dumps(now, ensure_ascii=False) + "\n")
