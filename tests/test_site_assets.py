"""The website links its stylesheet by a versioned URL that follows the file (#253).

The CDN in front of the site lets browsers keep style.css for hours, so a page whose markup
changes with its CSS must ask for a new URL, or returning visitors get the new page with the old
styles.
"""

import hashlib
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SITE = ROOT / "site"
LINK = re.compile(r'<link rel="stylesheet" href="([^"]+)">')


def _stylesheets() -> list[str]:
    return LINK.findall((SITE / "index.html").read_text(encoding="utf-8"))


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
