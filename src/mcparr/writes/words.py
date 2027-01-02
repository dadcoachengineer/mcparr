"""The plain words for a change's field, for every text a person or an assistant reads: the
question, the preview, the answer and the Journal's plan. A field's internal name stays where a
program reads it: a structured answer's ``field``, and what is hashed and signed.

Every field that a shipped action can name has its words in :data:`FIELDS`, which a test holds to
the actions."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Final

from mcparr.writes.spec import FIELD_NAME, stated


@dataclass(frozen=True)
class Field:
    """``name`` as it stands in a sentence. ``yes`` and ``no`` are what a read back says of a
    field that is true or false, where "name is yes" would say little. ``done`` is the name of a
    change that was made, where ``name`` reads as one still to come."""

    name: str
    plural: bool = False
    yes: str | None = None
    no: str | None = None
    done: str | None = None


FIELDS: Final = {
    "albums_as_asked": Field("albums as asked", plural=True),
    "approved": Field("approved", yes="it is shown approved", no="it is not shown approved"),
    "asked_tags_off_the_item": Field("asked tags no longer on it", plural=True),
    "asked_tags_on_the_item": Field("asked tags on it", plural=True),
    "category": Field("category"),
    "episodes_as_asked": Field("episodes as asked", plural=True),
    "foreignArtistId": Field("MusicBrainz id"),
    "id": Field("id"),
    "monitored": Field("monitored"),
    "quality_profile": Field("quality profile"),
    "restarted": Field("restarted", yes="it shows a restart", no="it shows no restart"),
    "running": Field("running", yes="the container is running", no="the container is not running"),
    "search_requested": Field("search requested"),
    "status": Field("status"),
    "tag": Field("tag"),
    "tag_exists": Field("tag there", yes="the tag is there", no="the tag is not there"),
    "tags": Field("tags", plural=True),
    "tags_to_add": Field("tags to add", plural=True, done="tags added"),
    "tags_to_remove": Field("tags to remove", plural=True, done="tags removed"),
    "tmdbId": Field("TMDB id"),
    "torrent": Field("torrent"),
    "tvdbId": Field("TVDB id"),
}


def _field(name: str) -> Field:
    """A name that no action of MCParr's has: its underscores as spaces. One that is not a name
    at all is shown as it came, which is as outside text."""
    found = FIELDS.get(name)
    if found is not None:
        return found
    return Field(name.replace("_", " ") if FIELD_NAME.fullmatch(name) else name)


def field_words(name: str, old: object) -> str:
    """A field's name in plain words. A tag with nothing before it is one that is made."""
    return "new tag" if name == "tag" and old is None else _field(name).name


def done_words(name: str, old: object) -> str:
    """:func:`field_words` for a change that was made."""
    return _field(name).done or field_words(name, old)


def begun(words: str) -> str:
    """``words`` at the start of a sentence."""
    return words[:1].upper() + words[1:]


def goes(name: str) -> str:
    return "go" if _field(name).plural else "goes"


def alone(name: str, old: object, new: object) -> bool:
    """Whether a change is said as "field: value": a list of what moves, or a new tag."""
    return stated(old, new) or (name == "tag" and old is None)


# A change that says nothing beyond what is asked, as it is said where it was made and where it
# was only asked for. A search is never said to be done: the app's answer proves the request.
_BARE: Final = {
    "approved": ("approved", "approval"),
    "restarted": ("restarted", "restart"),
    "search_requested": ("search requested", "search requested"),
}


def bare(name: str, old: object, new: object) -> bool:
    """Whether a change says nothing beyond what is asked: a restart, from not restarted to
    restarted, or a search. No sentence of it goes where the action is already named."""
    return name in _BARE and old is False and new is True


def asked(name: str, made: bool) -> str:
    """A bare change in an answer's message: done where it was read back, asked for otherwise."""
    done, wanted = _BARE[name]
    return done if made else wanted


def read(name: str, old: object, new: object, value: str, instead: str | None = None) -> str:
    """What a read back found: ``value`` is ``new`` as it is shown, and ``instead`` what was
    asked, where that is something else."""
    field = _field(name)
    said = field.yes if new is True else field.no if new is False else None
    if said is not None:
        return said
    found = f"{field_words(name, old)} {'are' if field.plural else 'is'} {value}"
    return found if instead is None else f"{found}, not {instead}"
