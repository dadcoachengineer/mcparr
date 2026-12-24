"""A real MCParr server process with the fake kind of ``markers_service``, for the lookup page's
tests (#333, 4h): ``python markers_server.py DATA_DIR``. What its one tool returns is read from
``DATA_DIR/case.json`` at each call, so a test sets it between two calls:
``{"texts": [...], "declared": [[value, category], ...]}``."""

from __future__ import annotations

import dataclasses
import json
import sys
from pathlib import Path

import anyio
import markers_service as ms

from mcparr.cli import serve_http
from mcparr.kinds import common
from mcparr.kinds.base import ServiceKind
from mcparr.kinds.common import PagedInput
from mcparr.safety.masker import Category, Literal
from mcparr.tools.registry import ToolContext


def kinds(data_dir: Path) -> dict[str, ServiceKind]:
    spec = ms.FAKENUM.tools[0]

    async def read(context: ToolContext, arguments: PagedInput) -> ms.Items:
        raw = json.loads((data_dir / "case.json").read_text(encoding="utf-8"))
        ms.CASE = ms.Case(
            texts=raw["texts"],
            sleep=raw.get("sleep", 0.0),
            declared=[Literal(v, Category(c)) for v, c in raw["declared"]],
        )
        return await ms.read(context, arguments)

    tool = dataclasses.replace(spec, run=read)
    return {ms.KIND: dataclasses.replace(ms.FAKENUM, tools=(tool,))}


if __name__ == "__main__":
    common.use_masker(ms.KIND)
    folder = Path(sys.argv[1])
    anyio.run(lambda: serve_http(folder, kinds=kinds(folder), env={}))
