"""A server process that asks a person about one change and kills itself at a chosen point, for
:mod:`writes.test_person_kill`. Run as a script: ``person_child.py DATA PORT POINT``."""

from __future__ import annotations

import sys
from pathlib import Path

import anyio
import pytest

from writes.confirm_child import Forward, around, die
from writes.person_rig import Person, make_rig, serving


async def main(data: Path, port: int, point: str) -> None:
    rig = make_rig(data, pytest.MonkeyPatch())
    rig.service._transport = Forward(port)
    who = Person()

    async def kill() -> None:
        die()

    if point == "while asked":
        who.meanwhile = kill
    else:
        around(rig.service.journal, "append_sending", before=True)
    async with serving(rig) as s, s.client(who) as c:
        await s.ask(c)


if __name__ == "__main__":
    anyio.run(main, Path(sys.argv[1]), int(sys.argv[2]), sys.argv[3])
