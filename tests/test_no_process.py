"""R2: MCParr starts no process and runs no command, in its own container or another."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

import mcparr

MODULES = {
    "subprocess",
    "multiprocessing",
    "pty",
    "concurrent.futures.process",
    "asyncio.subprocess",
}
CALLS = (
    "os.system",
    "os.popen",
    "os.exec",
    "os.spawn",
    "os.posix_spawn",
    "os.fork",
    "asyncio.create_subprocess",
    "asyncio.subprocess.",
    "anyio.run_process",
    "anyio.open_process",
    "anyio.to_process",
)
# Methods of an event loop, whatever the loop is called.
LOOP_METHODS = {"subprocess_exec", "subprocess_shell"}


def starts_a_process(text: str) -> list[str]:
    """What in a module's text could start a process: an import of a module that does, or a
    call by its usual name, also through another name for its module."""
    found = []
    tree = ast.parse(text)
    renamed = {
        alias.asname: alias.name
        for node in ast.walk(tree)
        if isinstance(node, ast.Import)
        for alias in node.names
        if alias.asname
    }
    for node in ast.walk(tree):
        match node:
            case ast.Import(names=names):
                found += [a.name for a in names if a.name in MODULES or a.name.startswith(CALLS)]
            case ast.ImportFrom(module=str(module), names=names):
                full = [module, *(f"{module}.{a.name}" for a in names)]
                found += [n for n in full if n in MODULES or n.startswith(CALLS)]
            case ast.Attribute(attr=attr):
                first, dot, rest = ast.unparse(node).partition(".")
                name = f"{renamed.get(first, first)}{dot}{rest}"
                if attr in LOOP_METHODS or name.startswith(CALLS):
                    found.append(name)
    return found


def test_the_package_starts_no_process() -> None:
    source = Path(mcparr.__file__).parent
    found = {
        path.relative_to(source).as_posix(): found
        for path in source.rglob("*.py")
        if (found := starts_a_process(path.read_text("utf-8")))
    }
    assert found == {}


@pytest.mark.parametrize(
    "text",
    [
        "import subprocess",
        "from subprocess import run",
        "from os import system",
        "import os\nos.execv('/bin/true', [])",
        "import asyncio\nasyncio.create_subprocess_exec('true')",
        "from anyio import run_process",
        "import multiprocessing",
        "from asyncio.subprocess import create_subprocess_exec",
        "from asyncio import subprocess",
        "loop.subprocess_exec(factory, 'true')",
        "loop.subprocess_shell(factory, 'true')",
        "import os as o\no.system('true')",
    ],
)
def test_the_check_sees(text: str) -> None:
    assert starts_a_process(text)
