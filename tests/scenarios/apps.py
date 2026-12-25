"""Every app of the made-up network: its kind, its address, and how it answers from the world.

``ALL_APPS`` is what a scenario stack serves. A kind that is not here is in ``NOT_IN_THE_WORLD``
with its reason; ``test_coverage.py`` fails for a kind that is in neither.
"""

from __future__ import annotations

import httpx
from deluge_server import PASSWORD as DELUGE_PASSWORD

from scenarios.apps_arr import autobrr, lidarr, prowlarr, radarr, seerr, sonarr
from scenarios.apps_base import App, stateless
from scenarios.apps_clients import deluge, qbittorrent, transmission
from scenarios.apps_extra import bazarr, maintainerr
from scenarios.apps_media import (
    EMBY,
    JELLYFIN,
    TRACEARR_KEY,
    mediabrowser,
    plex,
    tautulli,
    tracearr,
)
from scenarios.apps_ops import (
    KUMA_KEY,
    NPM_PASSWORD,
    NPM_USER,
    docker,
    docker_options,
    kuma,
    npm_serve,
    qbitmanage_options,
    tdarr,
)
from scenarios.apps_usenet import NZBGET_PASSWORD, NZBGET_USER, nzbget, sabnzbd

ALL_APPS: dict[str, App] = {
    app.instance: app
    for app in (
        App("seerr", "requests", "192.0.2.10", 5055, stateless(seerr)),
        App("sonarr", "tv", "192.0.2.11", 8989, stateless(sonarr), container="sonarr"),
        App(
            "radarr",
            "hd",
            "192.0.2.12",
            7878,
            stateless(radarr("hd", "5.14.0.9383")),
            container="radarr-hd",
            friendly="Movies in HD",
        ),
        App(
            "radarr",
            "uhd",
            "192.0.2.13",
            7878,
            stateless(radarr("uhd", "5.14.0.9383")),
            container="radarr-uhd",
            friendly="Movies in 4K",
        ),
        App("lidarr", "music", "192.0.2.16", 8686, stateless(lidarr)),
        App("bazarr", "subtitles", "192.0.2.17", 6767, stateless(bazarr)),
        App("maintainerr", "cleanup", "192.0.2.18", 6246, stateless(maintainerr), credential={}),
        App("sabnzbd", "usenet", "192.0.2.23", 8080, sabnzbd),
        App(
            "nzbget",
            "news",
            "192.0.2.24",
            6789,
            stateless(nzbget),
            credential={"username": NZBGET_USER, "password": NZBGET_PASSWORD},
        ),
        App("prowlarr", "indexers", "192.0.2.14", 9696, stateless(prowlarr)),
        App("autobrr", "announce", "192.0.2.15", 7474, stateless(autobrr)),
        App(
            "qbittorrent",
            "qbit",
            "192.0.2.20",
            8080,
            stateless(qbittorrent),
            credential={"api_key": "qbt_" + "fakefakefakefakefakefake0000"},
            container="qbittorrent",
        ),
        App(
            "plex",
            "plex",
            "192.0.2.30",
            32400,
            stateless(plex),
            credential={"token": "fake-plex-token-0000"},
        ),
        App("jellyfin", "jellyfin", "192.0.2.31", 8096, stateless(mediabrowser(JELLYFIN))),
        App("emby", "emby", "192.0.2.32", 8096, stateless(mediabrowser(EMBY))),
        App("tautulli", "tautulli", "192.0.2.33", 8181, stateless(tautulli)),
        App(
            "tracearr",
            "tracearr",
            "192.0.2.34",
            3000,
            stateless(tracearr),
            credential={"api_key": TRACEARR_KEY},
        ),
        App("tdarr", "tdarr", "192.0.2.35", 8265, stateless(tdarr), container="tdarr"),
        App("kuma", "kuma", "192.0.2.40", 3001, stateless(kuma), credential={"api_key": KUMA_KEY}),
        App(
            "docker",
            "docker",
            "192.0.2.41",
            2375,
            stateless(docker),
            credential={},
            options=docker_options,
        ),
        App(
            "npm",
            "npm",
            "192.0.2.42",
            81,
            npm_serve,
            credential={"username": NPM_USER, "password": NPM_PASSWORD},
        ),
        App(
            "qbitmanage",
            "jobs",
            "",
            0,
            stateless(lambda _w, _r: httpx.Response(404)),
            credential={},
            options=qbitmanage_options,
            has_url=False,
        ),
        App("transmission", "trans", "192.0.2.21", 9091, transmission, credential={}),
        App(
            "deluge",
            "deluge",
            "192.0.2.22",
            8112,
            deluge,
            credential={"password": DELUGE_PASSWORD},
        ),
    )
}

# A kind that is not in the world yet, and why. Adding one: write its app in an ``apps_*.py`` file,
# add it above, move it off this list, and add the links and questions it makes possible.
NOT_IN_THE_WORLD: dict[str, str] = {
    "flaresolverr": "a health check of a proxy: it names no title, person or download",
    "mousehole": "a health check and metrics of a helper: it names no title, person or download",
    "kometa": "reads a log file of a collections job: the world has one nightly job, qbit_manage",
    "recyclarr": "reads a log file of a profiles job: the world has one nightly job, qbit_manage",
    "readmeabook": "audiobook requests: the world has films, a show and an album, no books",
    "shelfmark": "book downloads: the world has no books",
    "calibreweb": "an ebook library read from files: the world has no books",
    "openaudible": "an audiobook library read from files: the world has no books",
    "threadfin": "live TV playlists: the world has no channels",
}
