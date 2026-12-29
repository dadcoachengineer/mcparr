"""A whole library as a list, filtered and sorted, for Radarr, Sonarr and Lidarr (#536).

These three apps answer their whole library in one request and have no paging or filter of their
own on it (``GET /api/v3/movie``, ``/api/v3/series``, ``/api/v1/artist`` take none of ``page``,
``pageSize``, ``sortKey`` or a size or date filter; see ``docs/services.md``). So the tool reads
that one answer as a stream (:func:`mcparr.kinds.common.read_each`), one entry at a time, and keeps
from each entry only a small :class:`Row`: the memory is that of the rows, never of the answer.
Filtering, sorting, the totals of the whole filter and the page are then worked out from the rows.

What a call says of itself, always: how many entries the app has (``library_total``), how many match
(``total``), how much space those take, and where to read on. A filter that an entry cannot answer
(no size, no date) leaves that entry out of the filter and counts it in ``unclear``: an entry the
app does not say is, for example, without a file is never counted as one without.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Annotated, Any, ClassVar, Final, Literal, Self

from pydantic import Field, field_validator

from mcparr.kinds.common import (
    NO_PLAY_DATA,
    PagedInput,
    fold,
    read_each,
    when,
)
from mcparr.tools.registry import ToolContext, ToolOutput

MAX_LIBRARY_OFFSET: Final = 1_000_000
GIB: Final = 1024**3
_ISO: Final = r"^\d{4}-\d{2}-\d{2}([T ]\d{2}:\d{2}(:\d{2}(\.\d{1,6})?)?)?(Z|[+-]\d{2}:\d{2})?$"

Sort = Literal["title", "size", "added"]
Order = Literal["ascending", "descending"]

# What each sort does when no order is asked for: a title from A, the biggest and the newest first.
DEFAULT_ORDER: Final[Mapping[str, Order]] = {
    "title": "ascending",
    "size": "descending",
    "added": "descending",
}

NOT_PLAYED: Final = (
    NO_PLAY_DATA + " For Jellyfin and Emby, jellyfin_library and emby_library say whether any user "
    "has marked an item as played. For Plex, tautulli_history and tracearr_history list the plays "
    "of every user, when those apps are set up; if none is, nothing here shows who played what."
)


def _day(value: object) -> str | None:
    """A date the caller gave, as ISO 8601 UTC; an error for text that is not one."""
    if value is None:
        return None
    normal = when(value)
    if normal is None:
        raise ValueError("give an ISO 8601 date or time, such as 2026-12-01")
    return normal


class LibraryInput(PagedInput):
    """What every library list takes: where to start, how to sort, and the filters that all three
    apps can answer."""

    pages_by = "offset"
    narrows: ClassVar[tuple[str, ...]] = (
        "has_file",
        "added_since",
        "added_before",
        "min_size_gb",
    )

    offset: Annotated[
        int,
        Field(
            ge=0,
            le=MAX_LIBRARY_OFFSET,
            description="Entries to skip in the filtered, sorted list: the next_offset of an "
            "earlier answer reads on",
        ),
    ] = 0
    has_file: bool | None = Field(
        default=None,
        description="true: only entries with a file on disk; false: only those without one",
    )
    min_size_gb: int | None = Field(
        default=None,
        ge=0,
        le=100_000,
        description="Only entries that take at least this many whole GiB on disk",
    )
    added_since: str | None = Field(
        default=None,
        max_length=40,
        pattern=_ISO,
        description="Only entries added to the app at or after this ISO 8601 date (UTC when it "
        "has no zone), such as 2026-12-01",
    )
    added_before: str | None = Field(
        default=None,
        max_length=40,
        pattern=_ISO,
        description="Only entries added to the app before this ISO 8601 date",
    )
    sort: Sort = Field(
        default="title",
        description="title (A to Z), size (the space they take on disk) or added (when the app "
        "got them). The order of each is the natural one unless `order` says otherwise",
    )
    order: Order | None = Field(
        default=None,
        description="ascending or descending; by default title ascending, size and added "
        "descending (biggest and newest first)",
    )

    @field_validator("added_since", "added_before")
    @classmethod
    def _iso(cls, value: str | None) -> str | None:
        return _day(value)


@dataclass(slots=True)
class Row:
    """What is kept of one entry of the app's list: what the filters and sorts read, and the values
    its projection needs, as a tuple (a dict of the same would cost three times the memory)."""

    title: str
    size: float | None
    added: str | None
    has_file: bool | None
    resolution: int | None
    entry: tuple[Any, ...] = field(repr=False)


def sort_title(entry: Mapping[str, Any], *names: str) -> str:
    """What an entry sorts by: its sort title where the app has one, else its title, as a person
    reads it (no case, no accents)."""
    for name in names:
        value = entry.get(name)
        if isinstance(value, str) and value.strip():
            return fold(value)
    return ""


@dataclass(slots=True)
class Selection:
    """The rows a filter keeps, sorted, and what is true of all of them."""

    library_total: int
    total: int
    size_bytes: float
    unclear: dict[str, int]
    not_stated: dict[str, int]
    page: list[Row]
    next_offset: int | None


# A filter of one app's own, by its argument's name: whether a row fits, or None where the app
# does not say, which leaves the row out and counts it in ``unclear``.
Also = tuple[str, Callable[[Row], bool | None]]


def select(
    rows: list[Row],
    arguments: LibraryInput,
    *,
    resolution: int | None = None,
    also: Sequence[Also] = (),
) -> Selection:
    """Filter ``rows`` as ``arguments`` ask, sort them, and cut the page from ``offset``.

    An entry that does not say what a filter asks about (no size, no date, no flag) is kept out of
    that filter and counted in ``unclear`` under the filter's name: it is not taken for a no.
    """
    wanted_since = datetime.fromisoformat(arguments.added_since) if arguments.added_since else None
    wanted_before = (
        datetime.fromisoformat(arguments.added_before) if arguments.added_before else None
    )
    minimum = None if arguments.min_size_gb is None else arguments.min_size_gb * GIB
    unclear: dict[str, int] = {}
    kept: list[Row] = []
    for row in rows:
        clear = True
        if arguments.has_file is not None and row.has_file is None:
            unclear["has_file"] = unclear.get("has_file", 0) + 1
            clear = False
        if minimum is not None and row.size is None:
            unclear["min_size_gb"] = unclear.get("min_size_gb", 0) + 1
            clear = False
        if (wanted_since or wanted_before) and row.added is None:
            unclear["added_since"] = unclear.get("added_since", 0) + 1
            clear = False
        if resolution is not None and row.resolution is None and row.has_file is not False:
            unclear["resolution"] = unclear.get("resolution", 0) + 1
            clear = False
        fits = True
        for name, answer in also:
            said = answer(row)
            if said is None:
                unclear[name] = unclear.get(name, 0) + 1
                clear = False
            elif not said:
                fits = False
        if not clear or not fits:
            continue
        if arguments.has_file is not None and row.has_file != arguments.has_file:
            continue
        if minimum is not None and (row.size or 0) < minimum:
            continue
        if row.added is not None:
            moment = datetime.fromisoformat(row.added)
            if wanted_since is not None and moment < wanted_since:
                continue
            if wanted_before is not None and moment >= wanted_before:
                continue
        if resolution is not None and row.resolution != resolution:
            continue
        kept.append(row)
    descending = (arguments.order or DEFAULT_ORDER[arguments.sort]) == "descending"
    # Title breaks every tie (the sorts are stable), and an entry with no size or date, which no
    # order can place, comes last in either order.
    kept.sort(key=lambda r: (r.title, str(r.entry[0])))
    if arguments.sort == "title":
        kept.sort(key=lambda r: (r.title, str(r.entry[0])), reverse=descending)
    else:
        by_size = arguments.sort == "size"
        known = [r for r in kept if (r.size if by_size else r.added) is not None]
        unknown = [r for r in kept if (r.size if by_size else r.added) is None]
        known.sort(
            key=lambda r: (r.size or 0.0) if by_size else (r.added or ""), reverse=descending
        )
        kept = [*known, *unknown]
    page = kept[arguments.offset : arguments.offset + arguments.limit]
    more = arguments.offset + len(page) < len(kept)
    return Selection(
        library_total=len(rows),
        total=len(kept),
        size_bytes=sum(r.size or 0 for r in kept),
        unclear=unclear,
        not_stated={
            name: count
            for name, count in (
                ("size", sum(1 for r in kept if r.size is None)),
                ("has_file", sum(1 for r in kept if r.has_file is None)),
            )
            if count
        },
        page=page,
        next_offset=arguments.offset + len(page) if more and page else None,
    )


class LibraryPage(ToolOutput):
    """The head of every library answer: the totals of the whole filter and where to read on."""

    counts_offset_rows = True

    items_field = "items"

    instance: str
    library_total: int
    total: int
    matching_size_bytes: float
    offset: int = Field(default=0, exclude_if=lambda value: value == 0)
    returned: int
    truncated: bool
    next_offset: int | None
    unclear: dict[str, int] | None = Field(
        default=None,
        exclude_if=lambda value: not value,
        description="How many entries could not answer a filter (no size, date, flag, status or "
        "episode numbers) and are "
        "left out of it, by the filter's name: they are not counted as matching or as not",
    )
    not_stated: dict[str, int] | None = Field(
        default=None,
        exclude_if=lambda value: not value,
        description="How many of the entries that match do not say their size or whether they "
        "have a file (the app sent no statistics): they are in total, and the space leaves them "
        "out",
    )

    def first(self, count: int) -> Self:
        """Cut to ``count`` items: reading on starts right after the last one kept."""
        shorter = super().first(count)
        return shorter.model_copy(update={"next_offset": self.offset + count})

    def own_notes(self) -> list[str]:
        said = [
            f"{self.total} of the {self.library_total} entries match, and take "
            f"{self.matching_size_bytes / GIB:.1f} GiB on disk together (the app's own sizes, "
            "for the whole filter, not only this page; a file linked into two entries is counted "
            "in both)."
        ]
        if self.unclear:
            names = ", ".join(f"{name}: {count}" for name, count in sorted(self.unclear.items()))
            said.append(
                f"Some entries do not say what a filter asks about and are left out of it, "
                f"neither matching nor not matching ({names})."
            )
        if self.not_stated:
            names = ", ".join(f"{name}: {count}" for name, count in sorted(self.not_stated.items()))
            said.append(
                "Some matching entries do not say their size, or whether they have a file (the "
                f"app sent no statistics): the space leaves them out ({names})."
            )
        return said


def header_text(page: LibraryPage, what: str) -> str:
    span = f" (items {page.offset + 1} to {page.offset + page.returned})" if page.returned else ""
    return f"{page.returned} of {page.total} matching {what}{span} of {page.library_total}"


async def read_library(
    context: ToolContext,
    instance: str,
    make: Callable[[dict[str, Any]], Row],
    row_keys: tuple[str, ...],
) -> list[Row]:
    """The app's whole library as :class:`Row`, read one entry at a time."""
    rows: list[Row] = []

    def take(entry: Any) -> None:
        if isinstance(entry, dict):
            rows.append(make(entry))

    await read_each(context, instance, "library", take, rows=row_keys)
    return rows
