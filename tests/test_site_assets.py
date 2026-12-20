"""The website links its stylesheet by a versioned URL that follows the file (#253).

The CDN in front of the site lets browsers keep style.css for hours, so a page whose markup
changes with its CSS must ask for a new URL, or returning visitors get the new page with the old
styles.
"""

import hashlib
import re
import struct
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SITE = ROOT / "site"
LINK = re.compile(r"<link\b[^>]*>")
REL = re.compile(r'\brel="stylesheet"')
HREF = re.compile(r'\bhref="([^"]+)"')


def _stylesheet_hrefs(page: str) -> list[str]:
    return [m.group(1) for tag in LINK.findall(page) if REL.search(tag) and (m := HREF.search(tag))]


def _stylesheets() -> list[str]:
    return _stylesheet_hrefs((SITE / "index.html").read_text(encoding="utf-8"))


def test_stylesheet_links_are_found_whatever_the_attribute_order() -> None:
    page = (
        '<link rel="stylesheet" href="a.css">'
        '<link href="b.css" rel="stylesheet">'
        '<link rel="icon" href="c.svg">'
    )
    assert _stylesheet_hrefs(page) == ["a.css", "b.css"]


def test_the_page_links_one_stylesheet() -> None:
    assert len(_stylesheets()) == 1


def test_the_stylesheet_version_is_the_hash_of_the_file() -> None:
    digest = hashlib.sha256((SITE / "style.css").read_bytes()).hexdigest()[:12]
    assert _stylesheets() == [f"style.css?v={digest}"], (
        f"update the stylesheet link in site/index.html to style.css?v={digest}"
    )


def test_no_video_is_wider_than_the_page_without_its_styles() -> None:
    page = (SITE / "index.html").read_text(encoding="utf-8")
    widths = [int(w) for w in re.findall(r'<video\b[^>]*\bwidth="(\d+)"', page)]
    assert widths, "the page has a video with a width"
    assert all(w <= 1024 for w in widths)


def _meta(page: str, prop: str) -> str:
    match = re.search(rf'<meta property="{re.escape(prop)}" content="([^"]+)">', page)
    assert match, f"the page has no {prop}"
    return match.group(1)


def test_the_link_preview_image_is_on_the_site_at_its_stated_size() -> None:
    page = (SITE / "index.html").read_text(encoding="utf-8")
    url = _meta(page, "og:image")
    prefix = "https://mcparr.com/"
    assert url.startswith(prefix)
    image = SITE / url.removeprefix(prefix)
    assert image.is_file(), f"{image} is missing"
    header = image.read_bytes()[:24]
    assert header[:8] == b"\x89PNG\r\n\x1a\n", "the preview image is a PNG"
    width, height = struct.unpack(">II", header[16:24])
    assert (width, height) == (
        int(_meta(page, "og:image:width")),
        int(_meta(page, "og:image:height")),
    )
