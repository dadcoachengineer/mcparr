"""Log lines in the text format qbit_manage and Kometa share.

qbit_manage (MIT; ``modules/logs.py`` at v5.0.0) took its logger from Kometa (MIT;
``modules/logs.py`` at v2.5.5 and v2.2.0), and both write one record a line, as::

    [<YYYY-MM-DD HH:MM:SS,mmm>] [<file>:<line>]   [<LEVEL>]   | <message, padded> |

Each logs a message with a newline as several lines, and every line after the first has 65
spaces in place of the time and the file, so it matches no record. Kometa makes one exception: a
later line that starts with a bar, and every line after it, gets a full prefix of its own, so in
its log a message can make records (:mod:`mcparr.kinds.kometa` reads only the structure of a
run's end, for that reason). Those records have the first line's file, line and level.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from typing import Final

TIME: Final = r"([0-9]{4}-[0-9]{2}-[0-9]{2} [0-9]{2}:[0-9]{2}:[0-9]{2}),[0-9]{3}"
_TEXT_LINE: Final = re.compile(rf"\[{TIME}\] (\[[^\]]{{0,200}}\]) +(\[[A-Z]{{1,10}}\]) +(.*)")
# str(timedelta) without its fraction: "0:00:12", or "1 day, 2:03:04" for a day or more.
RUN_TIME: Final = r"(?:[0-9]{1,6} days?, )?[0-9]{1,2}:[0-9]{2}:[0-9]{2}"


@dataclass(frozen=True)
class Record:
    time: str
    message: str
    # The file and line that logged it, and its level: "[<file>:<line>] [<LEVEL>]".
    source: str = ""


def lines(content: bytes, cut: bool) -> list[str]:
    """The lines of a part of a log; ``cut`` says the part began inside a line.

    Split on "\\n" only, as both apps split their messages. str.splitlines() would also split on
    U+2028, U+0085 and other separators that a torrent name or a title can hold, so one logged
    message could forge whole records of its own. (A "\\r" before a "\\n" is whitespace: the
    message is stripped.)
    """
    split = content.decode("utf-8", errors="replace").split("\n")
    return split[1:] if cut else split


def text_record(line: str) -> Record | None:
    """The time, message and source of one text-format line, or None for any other line."""
    matched = _TEXT_LINE.fullmatch(line)
    if matched is None:
        return None
    # A message sits between bars, padded to the screen width.
    message = matched.group(4).strip().strip("|").strip()
    return Record(matched.group(1), message, f"{matched.group(2)} {matched.group(3)}")


def iso(time: str) -> str:
    """A log time, "YYYY-MM-DD HH:MM:SS", as ISO 8601 with no zone (the app's local time)."""
    return time.replace(" ", "T")
