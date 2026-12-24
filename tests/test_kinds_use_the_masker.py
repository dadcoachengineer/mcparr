"""A kind's text goes out through the shared masker, and a new kind need do nothing for it (#333).

``text()`` and ``message()`` (``kinds/common.py``) are the masker's path for every kind. This test
is a tripwire for the plain case, not a proof: it reads each module under ``mcparr/kinds`` and
fails where one *calls* ``redact``, ``redact_within``, ``fence``, ``one_line``, ``bounded_text``
or ``text_keeping`` by name, also when imported under another name. It does not see a helper that
returns raw text, ``fn = redact``, an f-string or a list of raw text, or ``ToolError(str(error))``:
review looks for those.
"""

from __future__ import annotations

import ast
import importlib
import pkgutil
from pathlib import Path

import pytest

import mcparr.kinds as kinds_package

# What a kind may call, and where: a pass of the kind's own that runs on the masker's answer
# (autobrr), a check that a value is one the redactor leaves alone (OpenAudible), and text that
# ``text()`` has masked and that the kind fences again to cut it its own way (Tdarr).
ALLOWED: dict[str, frozenset[str]] = {
    "autobrr": frozenset({"redact", "one_line"}),
    "openaudible": frozenset({"redact"}),
    "tdarr": frozenset({"fence", "one_line"}),
    "npm": frozenset({"one_line"}),
    # An image's tag, whose form tells a version of four numbers from an address (#410).
    "docker": frozenset({"text_keeping"}),
}
OUT_PAST_THE_MASKER = frozenset(
    {"redact", "redact_within", "fence", "one_line", "bounded_text", "text_keeping"}
)


def _modules() -> list[str]:
    return sorted(
        info.name for info in pkgutil.iter_modules(kinds_package.__path__) if info.name != "common"
    )


def _called(module: str) -> set[str]:
    path = Path(str(importlib.import_module(f"mcparr.kinds.{module}").__file__))
    return _calls(path.read_text(encoding="utf-8"))


def _calls(source: str) -> set[str]:
    tree = ast.parse(source)
    # A name imported under another name (``import fence as _f``) is the same function.
    original: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            for alias in node.names:
                original[alias.asname or alias.name] = alias.name
    names: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            func = node.func
            if isinstance(func, ast.Name):
                names.add(original.get(func.id, func.id))
            elif isinstance(func, ast.Attribute):
                names.add(func.attr)
    return names & OUT_PAST_THE_MASKER


def test_the_kinds_are_found() -> None:
    assert {"sonarr", "kuma", "autobrr", "tdarr"} <= set(_modules())


@pytest.mark.parametrize("module", _modules())
def test_a_kind_puts_no_text_out_past_the_masker(module: str) -> None:
    assert _called(module) <= ALLOWED.get(module, frozenset()), (
        f"{module} calls the redactor or the fence on text it returns: use text() or message() "
        "(and declare= for what the kind knows is sensitive), which are the masker's path"
    )


def test_what_is_allowed_is_used() -> None:
    # A stale allowance is a hole left open: each is a call the module still makes.
    for module, names in ALLOWED.items():
        assert names <= _called(module), module


def test_an_import_under_another_name_is_still_found() -> None:
    aliased = "from mcparr.safety.fence import fence as _f\n_f('s', 'f', 'x')\n"
    assert _calls(aliased) == {"fence"}
    assert _calls("import mcparr.safety.redact as r\nr.redact('x')\n") == {"redact"}
    assert _calls("text('s', 'f', 'x')\n") == set()
