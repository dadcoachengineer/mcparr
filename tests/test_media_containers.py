"""Which containers run an app MCParr knows, for the grouping on the Instances page (#503)."""

from __future__ import annotations

import pytest

from mcparr.kinds import KINDS
from mcparr.kinds.base import Choice
from mcparr.kinds.docker import container_choices
from mcparr.web import instances as inst
from mcparr.web.media_containers import grouped, is_media_service


def media(name: str, image: str | None = None, service: str | None = None) -> bool:
    return is_media_service(Choice(name, image, service))


@pytest.mark.parametrize(
    ("name", "image", "service"),
    [
        ("anything", "linuxserver/sonarr", None),
        ("anything", "lscr.io/linuxserver/radarr:latest", None),
        ("anything", "ghcr.io/hotio/radarr:release", None),
        ("anything", "plexinc/pms-docker", None),
        ("anything", "plexinc/pms-docker:1.40@sha256:" + "a" * 64, None),
        ("anything", "crocodilestick/calibre-web-automated", None),
        ("anything", "louislam/uptime-kuma:1", None),
        ("anything", "jc21/nginx-proxy-manager", None),
        ("anything", "emby/embyserver", None),
        ("anything", "haveagitgat/tdarr_node", None),
        ("anything", "fallenbagel/jellyseerr", None),
        ("anything", "ghcr.io/stuffanthings/qbit_manage", None),
        ("anything", "linuxserver/qbittorrent", None),
        ("anything", "binhex/arch-radarr", None),
        ("anything", "binhex/arch-radarr:latest", None),
        ("anything", "someone/radarrvpn", None),
        ("anything", "someone/radarr-vpn", None),
        ("anything", "binhex/arch-sonarr", None),
        ("arch-radarr", None, None),
        ("radarrvpn", None, None),
        ("anything", None, "radarrvpn"),
        ("anything", "localhost:5000/team/threadfin:2", None),
        ("sonarr", None, None),
        ("Sonarr", None, None),
        ("stack-sonarr-1", None, None),
        ("stack_sonarr_1", None, None),
        ("anything", None, "radarr"),
        ("anything", "someone/custom-build", "prowlarr"),
        ("uptime-kuma", None, None),
        ("calibre-web-automated", None, None),
        ("tracearr", None, None),
    ],
)
def test_a_container_of_an_app_mcparr_knows_is_a_media_service(
    name: str, image: str | None, service: str | None
) -> None:
    assert media(name, image, service)


@pytest.mark.parametrize(
    ("name", "image", "service"),
    [
        ("sonarr-exporter", None, None),
        ("sonarr-exporter-1", None, None),
        ("my-plexiglass", None, None),
        ("plexiglass", "someone/plexiglass", None),
        ("anything", "ghcr.io/onedr0p/exportarr", None),
        ("anything", "linuxserver/sonarr-helper", None),
        ("web", "nginx:latest", None),
        ("db", "postgres:16", "database"),
        ("npm", None, None),  # too short to be sure
        ("docker", "docker:dind", None),
        ("docker", None, None),
        ("radarr-hd", None, None),
        ("not-sonarr", None, None),
        ("sonarr-1-extra", None, None),
        ("sonarr-4k", "someone/unknown", None),
        ("anything", "someone/arch-vpn", None),
        ("anything", "someone/vpn", None),
        ("anything", "someone/arch-unknownvpn", None),
        ("arch", None, None),
        ("1", None, None),
    ],
)
def test_where_in_doubt_a_container_is_an_other_container(
    name: str, image: str | None, service: str | None
) -> None:
    assert not media(name, image, service)


def test_a_kind_with_a_label_joins_by_itself(monkeypatch: pytest.MonkeyPatch) -> None:
    assert not media("fancyapp")
    monkeypatch.setitem(inst.KIND_LABELS, "fancyapp", inst.KindLabel("FancyApp", "Other"))
    assert media("fancyapp")
    assert media("x", "someone/fancyapp:1")


def test_every_kind_with_a_label_names_its_own_container() -> None:
    for kind in KINDS:
        if kind == "docker" or len(kind) < 4:
            continue
        assert media(kind), kind


def test_the_page_gets_each_container_with_its_group_and_whether_it_is_stopped() -> None:
    listed = [
        {"Names": ["/tv"], "Image": "linuxserver/sonarr", "State": "running"},
        {"Names": ["/old"], "Image": "ghcr.io/hotio/radarr:release", "State": "exited"},
        {"Names": ["/db"], "Image": "postgres:16", "State": "running"},
        {
            "Names": ["/svc"],
            "Image": "x/y",
            "State": "running",
            "Labels": {"com.docker.compose.service": "bazarr"},
        },
    ]
    assert grouped(container_choices(listed)) == [
        {"name": "db", "media": False, "stopped": False},
        {"name": "old", "media": True, "stopped": True},
        {"name": "svc", "media": True, "stopped": False},
        {"name": "tv", "media": True, "stopped": False},
    ]
