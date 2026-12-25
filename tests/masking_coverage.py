"""Which texts a group of services returns through ``text()`` and ``message()``, and whether a
masking corpus reaches each of them (#333, step 3).

:func:`called_fields` reads a kind's module (it does not run it) for every ``text(KIND, "field",
...)`` and ``message(...)`` call, also one through a module (``common.text``) or under another name
(``import text as shown``), and :func:`uncovered` says which of those fields no case of the corpus
holds. :func:`calls_for_another` finds the calls that name another service than their module's own.
Text that a tool returns without either function isn't seen here: each group's test lists that.
A call whose field is not a string constant is returned as ``"<not a constant>"``, so it fails the
check too. A corpus case is ``(service, field, text)``.
"""

from __future__ import annotations

import ast
import inspect
from collections.abc import Iterable
from types import ModuleType

NOT_A_CONSTANT = "<not a constant>"
CALLS = frozenset({"text", "message", "device_text"})


def _calls(module: ModuleType) -> list[tuple[ast.expr | None, ast.expr | None]]:
    """The service and the field that each call in ``module``'s source is given."""
    tree = ast.parse(inspect.getsource(module))
    names = set(CALLS)
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            names |= {a.asname for a in node.names if a.name in CALLS and a.asname}
    found: list[tuple[ast.expr | None, ast.expr | None]] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        named = {k.arg: k.value for k in node.keywords}
        if isinstance(node.func, ast.Attribute):
            # ``output.text()`` is a method that is given neither.
            if node.func.attr not in CALLS or not (node.args or named):
                continue
        elif not (isinstance(node.func, ast.Name) and node.func.id in names):
            continue
        service = node.args[0] if node.args else named.get("service")
        found.append((service, node.args[1] if len(node.args) > 1 else named.get("field")))
    return found


def calls_for_another(module: ModuleType) -> set[str]:
    """The field of each call whose service is not the module's own ``KIND``."""
    return {
        str(field.value) if isinstance(field, ast.Constant) else NOT_A_CONSTANT
        for service, field in _calls(module)
        if not _is_own(service, module)
    }


# The one module whose calls name the service by its dialect's ``d.kind``: each kind that calls it
# names itself. In any other module such a call is a call for another service.
SHARED = "mcparr.kinds.mediabrowser"


def _is_own(service: ast.expr | None, module: ModuleType) -> bool:
    """``KIND``, or, in :data:`SHARED` only, ``d.kind``."""
    if isinstance(service, ast.Name):
        return service.id == "KIND"
    return (
        module.__name__ == SHARED
        and isinstance(service, ast.Attribute)
        and service.attr == "kind"
        and isinstance(service.value, ast.Name)
        and service.value.id == "d"
    )


def called_fields(module: ModuleType) -> set[str]:
    """The field of each ``text()`` and ``message()`` call in ``module``'s source."""
    found: set[str] = set()
    for _, field in _calls(module):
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
