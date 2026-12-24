"""Which containers on a Docker host run an app MCParr knows (#503): the interface lists them
first, since they are the logs an operator usually wants an assistant to read.

The rule runs here, on the server, and only on what ``GET /containers/json`` already gives: the
image, the container's name and its Compose service. The image decides first. Then the Compose
service, then the container's own name, which may carry a Compose project and a number
(``stack-sonarr-1``). The popular builds ``arch-radarr`` and ``radarrvpn`` count.
A name counts only as whole words and only as the whole of the image's name
(the last part of its path, with no tag), of the service, or of the container's name: so
``sonarr-exporter`` and ``my-plexiglass`` are not media services. Where it is in doubt, a container
is an other container: nothing is lost there, since it is listed all the same and nothing is
checked for the operator.

The names come from the kinds MCParr has (:data:`KIND_LABELS`: the kind, the app's title, the
other names it covers and the image names the kind declares), so a new kind joins by itself.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Final

from mcparr.kinds.base import Choice
from mcparr.web.instances import KIND_LABELS

__all__ = ["is_media_service"]

_WORDS: Final = re.compile(r"[a-z0-9]+")
# A name this short is too likely to be a word of something else (``npm``).
_MIN_LENGTH: Final = 4
# The kinds that name no app a container runs: Docker itself.
_NOT_APPS: Final = frozenset({"docker"})


def _words(text: str) -> tuple[str, ...]:
    return tuple(_WORDS.findall(text.casefold()))


def _terms() -> frozenset[tuple[str, ...]]:
    found: set[tuple[str, ...]] = set()
    for kind, label in KIND_LABELS.items():
        if kind in _NOT_APPS:
            continue
        for name in (kind, label.title, *label.also, *label.images):
            words = _words(name)
            if words and len("".join(words)) >= _MIN_LENGTH:
                found.add(words)
    return frozenset(found)


def _image_name(image: str) -> tuple[str, ...]:
    """The last part of an image reference, without its tag or digest: the reference
    ``ghcr.io/hotio/radarr:release`` gives ``radarr``."""
    reference = image.split("@", 1)[0].rsplit("/", 1)[-1]
    return _words(reference.split(":", 1)[0])


def _forms(words: tuple[str, ...]) -> list[tuple[str, ...]]:
    """``words`` and the forms a popular build of an app is named in: with the prefix ``arch-``
    (``binhex/arch-radarr``) and with an ending ``vpn``, glued on or apart, when what is
    left is a name. The rest must still be a whole name of an app: ``arch-vpn`` alone is nothing."""
    found = [words]
    if len(words) > 1 and words[0] == "arch":
        found.append(words[1:])
    for form in list(found):
        last = form[-1]
        if len(form) > 1 and last == "vpn":
            found.append(form[:-1])
        elif len(last) > 3 and last.endswith("vpn"):
            found.append((*form[:-1], last[:-3]))
    return found


def _named(words: tuple[str, ...], terms: frozenset[tuple[str, ...]]) -> bool:
    """Whether ``words`` are one app's name, or a Compose container's (project, app, number)."""
    if any(form in terms for form in _forms(words)):
        return True
    return (
        len(words) >= 2
        and words[-1].isdigit()
        and any(words[-1 - len(term) : -1] == term for term in terms)
    )


def is_media_service(choice: Choice, terms: frozenset[tuple[str, ...]] | None = None) -> bool:
    """Whether ``choice`` is a container of an app MCParr knows."""
    known = _terms() if terms is None else terms
    if choice.image is not None and any(f in known for f in _forms(_image_name(choice.image))):
        return True
    if choice.service is not None and any(f in known for f in _forms(_words(choice.service))):
        return True
    return _named(_words(choice.name), known)


def grouped(choices: list[Choice]) -> list[Mapping[str, object]]:
    """The choices as the page gets them, each with its group and whether it is stopped."""
    terms = _terms()
    return [
        {"name": c.name, "media": is_media_service(c, terms), "stopped": not c.running}
        for c in choices
    ]
