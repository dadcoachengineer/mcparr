"""What of a dotted run of name characters is a release's name, and not a host name (#384, #443).

A release's name (``Some.Show.S01E02.1080p.WEB-DL.x264-GRP``) is a run of labels joined by dots,
and a host name is too. Where a kind masks host names, these tell the two apart by what a release's
name has that no host name and no key has: a resolution, an episode, a known source or codec, a
year, a file extension, each label after the first sign being one a release has, and each label
before it a word as a title has them. The tables of those labels are private to this module.

- :func:`is_release_name` is the yes or no for a run.
- :func:`release` is what of a name that proves to be one may be shown (a file name).
- :data:`HOST_NAME` and :data:`HOST_NAME_MARKED` match a host name, and :data:`NAME_RUN` the dotted
  run of name characters that starts at a match.
- :func:`keep_known_names` masks each host name in a text, but shows a release's name as
  :func:`release` gives it, and the names that the text is about.
"""

from __future__ import annotations

import bisect
import re
from typing import Final

from mcparr.safety.redact import HELD_MARK, REDACTED, REDACTED_HOST, mark_room
from mcparr.safety.shown import current_setting

__all__ = [
    "HOST_NAME",
    "HOST_NAME_MARKED",
    "NAME_RUN",
    "is_release_name",
    "keep_known_names",
    "release",
]

# A DNS name: two or more labels, the last one letters (a TLS error can name a certificate's host).
HOST_NAME: Final = re.compile(
    # A label of 1 to 63 characters that neither starts nor ends with "-".
    rf"(?<![A-Za-z0-9.-])(?:(?!-){mark_room('A-Za-z0-9-', 1, 63)}(?<!-)\.)+"
    r"[A-Za-z]{2,63}"
    r"(?![A-Za-z0-9-])"
)
# The dotted run of name characters that starts at a host-name match: the whole name it is part of.
NAME_RUN: Final = re.compile(r"[A-Za-z0-9-]++(?:\.[A-Za-z0-9-]++)*+")
_SUBTITLE_EXTENSIONS: Final = frozenset({"srt", "ass", "ssa", "vtt", "idx", "sup", "smi"})
# The extensions of a media, subtitle, archive or torrent file. Not ``.zip``, ``.mov``, ``.ts`` or
# ``.sub``: a host name may end in one, so such a name has no way to prove it is not a host.
_FILE_EXTENSIONS: Final = _SUBTITLE_EXTENSIONS | {
    *("mkv", "mp4", "m4v", "avi", "wmv", "mpg", "mpeg", "flv", "webm", "ogm", "ogv", "vob"),
    *("divx", "m2ts", "flac", "aac", "ogg", "opus", "m4a", "m4b", "wav", "wma", "ape", "mp3"),
    *("rar", "tar", "tgz", "7z", "bz2", "iso", "torrent"),
}
# What a release's name has that no host name and no key has (#384). A name is shown only if one of
# these stands in it as a label of its own, after at least one other label. Strong signs: a
# resolution (``1080p``), an episode (``S01E02``) or a known source or codec. A year (``2023``)
# alone is not enough to show the label before it.
_RESOLUTION: Final = re.compile(r"[0-9]{3,4}[pi]|4k|8k", re.IGNORECASE)
_EPISODE: Final = re.compile(r"s[0-9]{1,3}(?:e[0-9]{1,4})*|[0-9]{1,2}x[0-9]{2,3}", re.IGNORECASE)
_YEAR: Final = re.compile(r"(?:19|20)[0-9]{2}")
_STRONG_WORDS: Final = frozenset(
    {
        *("bluray", "bdrip", "brrip", "webrip", "web", "hdtv", "pdtv", "dvdrip", "dvd", "remux"),
        *("hdrip", "bd", "uhd", "x264", "x265", "h264", "h265", "hevc", "avc", "xvid", "divx"),
        *("vc1", "av1", "mpeg2"),
    }
)
# Labels that may follow the first sign: more of the same, and the usual tags of a release. Not a
# word that a host name could end in; a language code only in a subtitle's name, and not one that is
# a country's domain (``fr``, ``de``).
_TAG_WORDS: Final = _STRONG_WORDS | {
    *("hdr", "hdr10", "dv", "sdr", "proper", "repack", "internal", "extended", "uncut"),
    *("unrated", "remastered", "theatrical", "imax", "limited", "multi", "dual", "dubbed"),
    *("subbed", "complete", "atmos", "truehd", "dts", "aac", "ac3", "eac3", "ddp", "dd"),
    *("flac", "opus", "lpcm", "h", "x", "forced", "sdh", "dl", "hdr10", "rerip", "real"),
    # Streaming services, the languages of a release, and its other usual tags.
    *("amzn", "hulu", "dsnp", "atvp", "hmax", "max", "pcok", "dcu", "stan", "crav"),
    *("german", "french", "italian", "spanish", "english", "dutch", "russian", "swedish"),
    *("japanese", "korean", "chinese", "hindi", "nordic", "polish", "danish", "norwegian"),
    *("readnfo", "3d", "hsbs", "hybrid", "retail", "criterion", "colorized", "cut", "directors"),
    *("edition", "special", "collectors", "ultimate", "final", "uncensored", "anniversary"),
    *("restored", "batch", "funi", "adn", "hidive", "sample", "hdcam", "hdts", "hra"),
    *("telesync", "screener", "dvdscr", "webscr"),
}
_EXACT: Final = frozenset({"NF", "iT", "CR"})
_AUDIO: Final = re.compile(
    r"(?:ddp?|aac|e?ac|dts|flac|opus|lpcm|mp)[0-9]{1,3}|[0-9]{1,2}bit", re.IGNORECASE
)
_LANGUAGES: Final = frozenset(
    {
        *("en", "zh", "ja", "ko", "eng", "fre", "fra", "ger", "deu", "spa", "ita", "por", "dut"),
        *("rus", "jpn", "kor", "chi"),
    }
)
# A label of a title, as one has them: a word (``Matrix``, ``THE``, ``of``), digits (``1917``), or
# a word with one or two digits at its end (``Apollo13``), alone or joined by hyphens.
# Not a mix of cases or of letters and digits inside, as a key has.
_TITLE_PART: Final = r"(?:[A-Za-z][a-z']*|[A-Z]{2,}|[0-9]{1,4}|[A-Za-z][a-z]*[0-9]{1,2})"
_TITLE_WORD: Final = re.compile(rf"{_TITLE_PART}(?:-{_TITLE_PART}){{0,3}}")
# A label that ends the address a site puts before a name (``www.example.org.Some.Movie...``).
_ADDRESS_ENDS: Final = frozenset(
    {
        *("www", "com", "net", "org", "to", "me", "cc", "info", "io", "tv", "co", "biz", "xyz"),
        *("club", "vip", "pro", "top", "site", "online", "app", "dev", "us", "uk", "ru", "de"),
    }
)
# The group a tag may end in (``H264-NTb``, ``WEB-DL``): letters, and at most two digits at the end.
_GROUP: Final = re.compile(r"[A-Za-z]{1,20}(?:-[A-Za-z]{1,20})*[0-9]{0,2}")


def _tag(label: str) -> str:
    """The part of ``label`` before its first hyphen, in lower case; none of it is returned if the
    rest of the label is not a release group's name."""
    head, hyphen, group = label.partition("-")
    if hyphen and not _GROUP.fullmatch(group):
        return ""
    return head.lower()


def _strong(label: str) -> bool:
    shown = _tag(label)
    return bool(shown in _STRONG_WORDS or _RESOLUTION.fullmatch(shown) or _EPISODE.fullmatch(shown))


def _tail(label: str, before: str, subtitle: bool, extension: str) -> bool:
    """Whether ``label``, after the first sign and after the label ``before``, is one a release
    has: a sign, a tag, digits (``5.1``, ``264``), an audio format (``DDP5``), a year, and in a
    subtitle's name a language code after a label with a digit in it (``S01E02.en``)."""
    shown = _tag(label)
    if not shown:
        return False
    # Two-letter tags that are also a country's domain: only as written, ``NF``, ``iT`` and ``MA``
    # (after ``DTS-HD``).
    if label in _EXACT or (label == "MA" and before.lower().startswith("dts")):
        return True
    # ``Blu-ray`` is a tag as written in any case: its first part, ``blu``, is no tag of its own.
    if label.lower() == "blu-ray":
        return True
    if (
        shown in _TAG_WORDS
        or shown.isdigit()
        or _AUDIO.fullmatch(shown)
        or _strong(label)
        or _YEAR.fullmatch(shown)
    ):
        return True
    if extension == "torrent" and shown in _FILE_EXTENSIONS:
        return True
    return (
        subtitle
        and shown in _LANGUAGES
        and (any(c.isdigit() for c in before) or before.lower() in ("forced", "sdh"))
    )


def release(name: str) -> str | None:
    """What of ``name``, a dotted run of letters, digits and hyphens that the host-name pass
    matched, may be shown, or None if all of it is hidden. A name is shown only if it proves to be
    a release or an episode: it ends in a file extension, a label of it after the first is a sign
    (see ``_strong``) or a year, every label after the first sign is one a release has
    (``_tail``), nothing in it carries a held value's mark, and each label before the first sign is
    a word as a title has them. A site may put its address before a name: everything up to and
    with the last label there that is ``www`` or the end of an address is hidden as one marker. A
    host name glued to a title by a dot, with none of those, can't be told from the title."""
    *labels, extension = name.split(".")
    extension = extension.lower()
    if extension not in _FILE_EXTENSIONS or HELD_MARK in name.lower() or len(labels) < 2:
        return None
    first = next(
        (i for i, label in enumerate(labels) if i and (_strong(label) or _YEAR.fullmatch(label))),
        None,
    )
    if first is None or not all(_TITLE_WORD.fullmatch(x) for x in labels[:first]):
        return None
    subtitle = extension in _SUBTITLE_EXTENSIONS
    # After an episode, the episode's title may stand before the next sign.
    titled = _EPISODE.fullmatch(_tag(labels[first])) is not None
    for index in range(first + 1, len(labels)):
        label = labels[index]
        if titled and _TITLE_WORD.fullmatch(label):
            continue
        if not _tail(label, labels[index - 1], subtitle, extension):
            return None
        titled = _EPISODE.fullmatch(_tag(label)) is not None
    ends = [i for i, label in enumerate(labels[:first]) if label.lower() in _ADDRESS_ENDS]
    if not ends:
        return name
    hidden = ".".join(labels[: ends[-1] + 1])
    return REDACTED_HOST + name[len(hidden) :]


def is_release_name(run: str) -> bool:
    """Whether a dotted run of name characters is a release's name (``Some.Show.S01E02.1080p.
    WEB-GRP``): a label after the first is a season or episode, a year, a resolution, a source or
    a codec, every label before it is a word as a title has them, and every label after it is a
    tag, a number, a year or a group after a hyphen. Nothing else is: a name with no such mark, or
    with a label that is no tag (``news.example.net``), is a host."""
    labels = run.split(".")
    if len(labels) > 2 and labels[-1].lower() in _FILE_EXTENSIONS:
        labels.pop()
    if len(labels) < 2:
        return False
    first = next(
        (i for i, label in enumerate(labels) if i and (_strong(label) or _YEAR.fullmatch(label))),
        None,
    )
    if first is None:
        return False
    before = labels[:first]
    if any(label.lower() in _ADDRESS_ENDS for label in before):
        return False
    if not all(_TITLE_WORD.fullmatch(label) for label in before):
        return False
    titled = _EPISODE.fullmatch(_tag(labels[first])) is not None
    for index in range(first + 1, len(labels)):
        label = labels[index]
        if titled and _TITLE_WORD.fullmatch(label):
            continue
        if not _tail(label, labels[index - 1], False, ""):
            return False
        titled = _EPISODE.fullmatch(_tag(label)) is not None
    return True


# The same, on text that held a held value's mark (#212): also right after a marker and a ".",
# where the redactor masked a run the mark let it read whole, and with a last label that ends at a
# mark, which would otherwise be read with the mark's letters as one label too long.
_HOST_LABEL: Final = rf"(?!-){mark_room('A-Za-z0-9-', 1, 63)}(?<!-)\."
HOST_NAME_MARKED: Final = re.compile(
    rf"(?:(?<![A-Za-z0-9.-])|(?<={re.escape(REDACTED)}\.))"
    rf"(?:(?:{_HOST_LABEL})+"
    rf"(?:[A-Za-z]{{2,63}}(?![A-Za-z0-9-])|[A-Za-z]{{2,63}}?(?={HELD_MARK}))"
    # Or two labels or more up to a marker, which masked a last label the mark let a pass read
    # with the run after it.
    rf"|(?:{_HOST_LABEL})++(?={HELD_MARK}))"
)


def _name_spans(text_: str, names: tuple[str, ...]) -> list[tuple[int, int]]:
    """Where each of ``names`` stands in ``text_``, as written, one after the other."""
    spans: list[tuple[int, int]] = []
    for name in names:
        at = text_.find(name)
        while at != -1:
            spans.append((at, at + len(name)))
            at = text_.find(name, at + len(name))
    return sorted(spans)


def _in_a_name(
    spans: list[tuple[int, int]], starts: list[int], text_: str, start: int, end: int
) -> tuple[bool, bool]:
    """Whether ``start:end`` lies inside one of the ``spans``, which are sorted by ``starts``, and
    if so whether it is the entire name, white space at the ends aside: only such a run is judged
    as a host name from end to end."""
    at = bisect.bisect_right(starts, start) - 1
    if at < 0 or spans[at][1] < end:
        return False, False
    first, last = spans[at]
    return True, not text_[first:start].strip() and not text_[end:last].strip()


def _known_name(pattern: re.Pattern[str], run: str, whole: bool) -> str | None:
    """What of ``run``, a dotted run inside the release's own name, shows, or None to read it as
    any other run: all of it, but where it is the entire name and a host name from end to end
    (``bnc.example.net``) or starts with ``www.``, which are hidden as they are elsewhere. A run
    that goes on after what looks like a host (``Some.Movie.2023.1080p.x264-GRP``, where the
    pass matched ``Some.Movie``) is the name's own."""
    if whole and pattern.fullmatch(run) is not None:
        return None
    shown = release(run)
    if shown is not None:
        return shown
    return REDACTED_HOST if run.lower().startswith("www.") else run


def keep_known_names(pattern: re.Pattern[str], text_: str, names: tuple[str, ...] = ()) -> str:
    """``text_`` with each host name masked, but a release's name as ``release`` gives it, and
    the whole of ``names``, each of them the name of the release the text is about, which the same
    answer shows in its ``name`` field (#443): a dotted run that lies inside one, as it stands in
    the text with nothing taken out of it, is shown (a host name, a held value or a key beside or
    inside one has made the run longer or is a marker, so the run is not inside the name).
    Where the setting shows addresses, a name is left as it is unless it is a run with a value taken
    out in it or beside it: that one is part of the value, and stays hidden."""
    shows = bool(current_setting().address)
    pieces: list[str] = []
    done = 0
    spans = _name_spans(text_, names)
    starts = [span[0] for span in spans]
    for found in pattern.finditer(text_):
        if found.start() < done:
            continue
        run = NAME_RUN.match(text_, found.start())
        shown: str | None = None
        if run is not None:
            inside, whole = (
                _in_a_name(spans, starts, text_, run.start(), run.end())
                if spans
                else (False, False)
            )
            if inside:
                shown = _known_name(pattern, run.group(), whole)
            if shown is None:
                shown = release(run.group())
        if run is not None and shown is not None:
            pieces += (text_[done : found.start()], shown)
            done = run.end()
            continue
        around = text_[max(0, found.start() - len(HELD_MARK)) : found.end() + len(HELD_MARK)]
        kept = shows and HELD_MARK not in around
        pieces += (text_[done : found.start()], found.group() if kept else REDACTED_HOST)
        done = found.end()
    pieces.append(text_[done:])
    return "".join(pieces)
