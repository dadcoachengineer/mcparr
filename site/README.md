# MCParr's website

A static page: `index.html`, `style.css` and the images in `assets/`. No build step, no scripts, and
nothing loaded from another site (no fonts, analytics or CDNs), so any static host can serve the
folder as it is. Links to the project use `https://github.com/dadcoachengineer/mcparr`. The site's
home is `https://mcparr.com/`: the page's canonical link and its Open Graph tags (the title,
description and image a link preview shows) name it, so its absolute URLs work only once the
folder is served there. Every other asset and internal link is relative, so a preview still works
anywhere.

## Preview

From the repository's root:

```sh
python3 -m http.server --bind 127.0.0.1 -d site
```

then open <http://127.0.0.1:8000/>.

`index.html` links the stylesheet as `style.css?v=` plus the first 12 hex digits of its SHA-256,
so a browser that cached an older copy fetches the new one. When you change `style.css`, update
that link: `tests/test_site_assets.py` fails until it matches, and says what to write.

The layout follows the conventions of the arr projects' sites: a black top bar with uppercase
links, a grey hero with a demo video and a screenshot carousel, and feature rows on white. It is
MCParr's own code, with no code, CSS, icons or artwork from those projects (Radarr and Sonarr are
GPL-3.0). The carousel is links and CSS scroll snapping, so the page still runs no script. Its
icons are Lucide's (ISC), inline in an SVG sprite at the top of `index.html`, and listed in
`THIRD_PARTY_NOTICES`.

The demo video in `assets/demo/` is a screen recording of a real Claude Desktop session, with
MCParr connected to a stand-in stack that serves made-up example data. Only the waits are sped
up. The answers are as Claude wrote them. The captions are set in Inter (SIL Open Font License),
and the music was synthesized for the video. `docs/media/demo.webp` is the same video, silent, for
the project README.
The end card (the last 3.7 seconds, and the fade into it) says "Read-only by default" and "32
self-hosted apps". That line was changed in place: it was repainted in Inter Medium over the card,
and only the video from the keyframe at 32.07 seconds on was encoded again (`libx264`, CRF 20, as
before), so every earlier frame is bit for bit the one first recorded, and the audio is unchanged.
In `demo.webp` only the last five frames were encoded again. Do the same for a later change: the
line is centered, with its baseline at y 700 of the 1920 by 1080 card.

`assets/social-card.png` is the link preview, the image a shared link to the site shows on Reddit,
Facebook and the like. `scripts/social_card.py` draws it as an SVG and renders it with
`rsvg-convert`, in Inter: run `python3 site/scripts/social_card.py` after changing it.

## Serving it

`Dockerfile` builds an image that serves the page with an unprivileged nginx on port 8080: static
files only, with a Content-Security-Policy that allows no script and nothing from elsewhere, and
no version in its `Server` header.

Each change to the site on `main` publishes the image as `ghcr.io/dadcoachengineer/mcparr-site`,
tagged `main` and `sha-<commit>`, for linux/amd64 and linux/arm64, with a build provenance
attestation (`.github/workflows/site.yml`). Pin it by digest, and check it before you run it:

```sh
gh attestation verify oci://ghcr.io/dadcoachengineer/mcparr-site@sha256:<digest> \
  --owner dadcoachengineer
```

Or build it yourself, from the repository's root: `docker build -t mcparr-site site`.

```yaml
services:
  mcparr-site:
    image: ghcr.io/dadcoachengineer/mcparr-site@sha256:<digest>
    restart: unless-stopped
    read_only: true
    tmpfs:
      - /tmp
    ports:
      - "127.0.0.1:8080:8080"
```

It speaks plain HTTP: put it behind the reverse proxy or tunnel that holds the public name and its
TLS certificate. On a read-only root filesystem, the base image's start-up script notes that it
cannot modify `default.conf` to add IPv6; that is expected, and the page is served over IPv4. To
publish a new version of the page, move the digest to the new image. CI builds the image and runs
`scripts/smoke_site.sh` on it.

## Keeping it true

Every claim on the page comes from `README.md`, the guides in `docs/` or the source. When they
change, check the page against them, in particular:

- the services and their tool names (the per-service table in `docs/services.md`, and each kind's
  tools in `src/mcparr/kinds/`);
- the counts in the services heading: services are the rows of the per-service table in
  `docs/services.md` other than Stack; tools are the names `build_registry` in
  `src/mcparr/service.py` registers. The hero
  and the page's description name four services and count the rest ("20 other"), so they change
  with the service count too;
- the questions in "Features": each names only tools that exist and describes only
  fields they return (each tool's `ToolSpec` and output model in `src/mcparr/kinds/` and
  `src/mcparr/tools/`);
- the planned named actions in "Next: fixes you approve" (`docs/PRD.md` section 11, "Later, not in
  the MVP"): only its examples, marked as planned, with no dates;
- the hard rules (R1 to R7, `docs/PRD.md` section 6), which the page puts in plain words: each
  rule's one sentence must not promise more than the PRD's text;
- the quickstart (`README.md`, "Quickstart").

The page's copy is short and plain: product names rather than categories, one idea a sentence, no
semicolons and no dashes. Keep it that way.

## Screenshots

The screenshots in `assets/screenshots/` are taken by `scripts/screenshots.spec.ts`, with Playwright
from `ui/`. It starts MCParr on 127.0.0.1, port 9819, with a fresh data directory in the system's
temporary directory (removed at the end), creates an administrator, and routes the instance,
state, home and activity answers in the browser to made-up data on documentation addresses and
`.example` names, in the stack of `tests/scenarios`. The tool list is MCParr's own. Nothing is sent to any other service.

```sh
cd ui
npm ci
npm run build                        # builds the interface into the package
npx playwright install chromium      # once
NODE_PATH="$PWD/node_modules" npx playwright test --config ../site/scripts/screenshots.config.ts
```

`NODE_PATH` lets the script, which lives outside `ui/`, find Playwright in `ui/node_modules`.
Look at each new image before committing it.
