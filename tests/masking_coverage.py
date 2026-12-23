"""Which texts a group of services returns through ``text()`` and ``message()``, and whether a
masking corpus reaches each of them (#333, step 3).

:func:`called_fields` reads a kind's module (it does not run it) for every ``text(KIND, "field",
...)`` and ``message(...)`` call, and :func:`uncovered` says which of those fields no case of the
corpus holds. A call whose field is not a string constant is returned as ``"<not a constant>"``,
so it fails the check too. A corpus case is ``(service, field, text)``.
"""

from __future__ import annotations

import ast
import inspect
from collections.abc import Iterable
from types import ModuleType

NOT_A_CONSTANT = "<not a constant>"
CALLS = frozenset({"text", "message"})


def called_fields(module: ModuleType) -> set[str]:
    """The field of each ``text()`` and ``message()`` call in ``module``'s source."""
    found: set[str] = set()
    for node in ast.walk(ast.parse(inspect.getsource(module))):
        if not (
            isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in CALLS
        ):
            continue
        field: ast.expr | None = node.args[1] if len(node.args) > 1 else None
        for keyword in node.keywords:
            if keyword.arg == "field":
                field = keyword.value
        if isinstance(field, ast.Constant) and isinstance(field.value, str):
            found.add(field.value)
        else:
            found.add(NOT_A_CONSTANT)
    return found


def uncovered(modules: Iterable[ModuleType], cases: Iterable[tuple[str, str, str]]) -> set[str]:
    """``"<kind>.<field>"`` for each call in ``modules`` that no case of ``cases`` holds. A module
    names its kind in ``KIND``."""
    held = {(service, field) for service, field, _ in cases}
    return {
        f"{module.KIND}.{field}"
        for module in modules
        for field in called_fields(module)
        if (module.KIND, field) not in held
    }
