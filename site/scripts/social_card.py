"""Draw the website's link-preview card, ``site/assets/social-card.png`` (1280 by 640).

The card is an SVG rendered by ``rsvg-convert`` (librsvg), with its text set in Inter and Inter
Display (SIL Open Font License), which must be installed where it runs. From the repository's
root::

    python3 site/scripts/social_card.py
"""

import shutil
import subprocess
import tempfile
from html import escape
from pathlib import Path

WIDTH, HEIGHT = 1280, 640
BACKGROUND, TEAL = "#141414", "#14b8a6"
OUTPUT = Path(__file__).resolve().parent.parent / "assets" / "social-card.png"
DOT = "\u00b7"  # SVG collapses runs of spaces, so the gaps around it are single spaces
APPS = ("Sonarr", "Radarr", "Prowlarr", "qBittorrent", "Plex", "Tautulli", "Tdarr", "+25 more")

# MCParr's mark, as in site/assets/mark.svg, drawn at a scale.
MARK = (
    '<g transform="translate({x},{y}) scale({s})">'
    f'<circle cx="16" cy="16" r="15" fill="{TEAL}"/>'
    '<path d="M9 10L16 18L23 10M16 18v6" stroke="#fff" stroke-width="2.4" fill="none" '
    'stroke-linecap="round" stroke-linejoin="round"/>'
    '<circle cx="9" cy="10" r="2.8" fill="#fff"/><circle cx="23" cy="10" r="2.8" fill="#fff"/>'
    '<circle cx="16" cy="24" r="2.8" fill="#fff"/>'
    f'<circle cx="16" cy="18" r="2" fill="{TEAL}" stroke="#fff" stroke-width="1.8"/></g>'
)


def text(
    x: float,
    y: float,
    content: str,
    size: int,
    fill: str,
    weight: int = 400,
    family: str = "Inter",
    spacing: float = 0,
    anchor: str = "start",
) -> str:
    return (
        f'<text x="{x}" y="{y}" font-family="{family}" font-size="{size}" '
        f'font-weight="{weight}" fill="{fill}" letter-spacing="{spacing}" '
        f'text-anchor="{anchor}">{escape(content)}</text>'
    )


def card() -> str:
    glow = (
        f'<radialGradient id="glow" cx="0.1" cy="0.9" r="0.8">'
        f'<stop offset="0" stop-color="{TEAL}" stop-opacity="0.22"/>'
        f'<stop offset="1" stop-color="{TEAL}" stop-opacity="0"/></radialGradient>'
    )
    parts = [
        f'<rect width="{WIDTH}" height="{HEIGHT}" fill="{BACKGROUND}"/>',
        f'<rect width="{WIDTH}" height="{HEIGHT}" fill="url(#glow)"/>',
        MARK.format(x=72, y=62, s=1.6),
        text(136, 99, "MCParr", 38, "#f2f2f2", 700),
        text(72, 150, "AGENTIC OPS FOR YOUR MEDIA", 20, TEAL, 700, spacing=3),
        text(72, 262, "Ask your AI assistant why a show", 60, "#ffffff", 600, "Inter Display"),
        text(72, 334, "never made it to Plex.", 60, "#ffffff", 600, "Inter Display"),
        text(
            72, 398, "It checks Sonarr, the queue, qBittorrent and Plex in one go,", 27, "#c9cbcd"
        ),
        text(72, 436, "and tells you where things stalled.", 27, "#c9cbcd"),
    ]
    x = 72.0
    for app in APPS:
        width = 28 + 11.6 * len(app)
        parts.append(
            f'<rect x="{x}" y="478" width="{width:.0f}" height="40" rx="20" '
            f'fill="{TEAL}" fill-opacity="0.14" stroke="{TEAL}" stroke-opacity="0.55" '
            'stroke-width="1.5"/>'
        )
        parts.append(text(x + width / 2, 505, app, 19, "#d9f7f3", 600, anchor="middle"))
        x += width + 10
    parts += [
        f'<line x1="72" y1="560" x2="{WIDTH - 72}" y2="560" stroke="#ffffff" '
        'stroke-opacity="0.10"/>',
        text(
            72,
            600,
            f"Open source {DOT} Read-only by default {DOT} MCP server for 32 self-hosted apps",
            22,
            "#9a9c9e",
            500,
        ),
        text(WIDTH - 72, 600, "mcparr.com", 26, TEAL, 700, anchor="end"),
    ]
    return (
        f'<svg xmlns="http://www.w3.org/2000/svg" width="{WIDTH}" height="{HEIGHT}" '
        f'viewBox="0 0 {WIDTH} {HEIGHT}"><defs>{glow}</defs>{"".join(parts)}</svg>'
    )


def main() -> None:
    renderer = shutil.which("rsvg-convert")
    if renderer is None:
        raise SystemExit("rsvg-convert (librsvg) is needed to draw the card")
    with tempfile.TemporaryDirectory() as scratch:
        source = Path(scratch) / "social-card.svg"
        source.write_text(card(), encoding="utf-8")
        # The renderer's path comes from shutil.which and the arguments are our own files.
        subprocess.run([renderer, str(source), "-o", str(OUTPUT)], check=True)  # noqa: S603


if __name__ == "__main__":
    main()
