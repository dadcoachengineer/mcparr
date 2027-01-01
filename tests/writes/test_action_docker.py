"""``docker_restart_container``: what it reads, what it sends, and everything it refuses.

The fake Docker counts every request and never talks to a daemon."""

from __future__ import annotations

import copy
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from pydantic import BaseModel, ValidationError

from mcparr.config import Instance
from mcparr.kinds import KINDS
from mcparr.outbound.client import ServiceClient, ServiceError
from mcparr.outbound.rules import RequestList
from mcparr.writes import shipped
from mcparr.writes.actions import docker as action
from mcparr.writes.actions.docker import RESTART_CONTAINER, RestartInput
from mcparr.writes.classes import ActionClass, Confirmer, PersonReason
from mcparr.writes.own_container import OwnContainer
from mcparr.writes.settings import Restarts, Tags, resolve
from mcparr.writes.spec import (
    Change,
    ExpectedRequest,
    MediaServer,
    Outcome,
    Plan,
    PlanRefused,
    WriteSender,
)
from mcparr.writes.wclient import WriteClient
from mcparr.writes.wrules import WriteList, build_write_request

pytestmark = pytest.mark.anyio

BASE = "http://192.0.2.20:2375"
INSTANCE = "box"
ID = "c" * 64
OTHER_ID = "d" * 64
ME = "e" * 64
NAME = "sonarr"
OLD = "2030-01-01T00:00:00.123456789Z"
NEW = "2030-01-01T01:00:00.5Z"
INSPECT = ("GET", f"/containers/{NAME}/json")
LIST = ("GET", "/containers/json")
RESTART = ("POST", f"/containers/{NAME}/restart")
NOT_IN_A_CONTAINER = OwnContainer(inside=False)


def inspection(name: str = NAME, ident: str = ID) -> dict[str, Any]:
    """An inspection as the Engine gives it, with what MCParr must never tell."""
    return {
        "Id": ident,
        "Name": f"/{name}",
        "RestartCount": 0,
        "State": {
            "Status": "running",
            "Running": True,
            "Paused": False,
            "Restarting": False,
            "StartedAt": OLD,
        },
        "HostConfig": {"AutoRemove": False, "NetworkMode": "bridge", "Links": None},
        "Config": {
            "Image": "lscr.io/linuxserver/sonarr:latest",
            "Hostname": ident[:12],
            "Env": ["PASSWORD=fake-password-0000"],
            "Labels": {"com.docker.compose.service": name, "secret": "fake-label-0000"},
            "StopTimeout": None,
        },
        "Mounts": [{"Type": "bind", "Source": "/srv/fake/config", "Destination": "/config"}],
        "NetworkSettings": {
            "Networks": {"media": {"Aliases": [name], "IPAddress": "198.51.100.7"}}
        },
    }


def row(ident: str, name: str, mode: str = "bridge", state: str = "running") -> dict[str, Any]:
    return {"Id": ident, "Names": [f"/{name}"], "State": state, "HostConfig": {"NetworkMode": mode}}


class FakeDocker:
    """Holds one container and restarts it as the Engine does. Every request is kept."""

    def __init__(self, found: dict[str, Any] | None = None) -> None:
        self.found = inspection() if found is None else found
        self.rows = [row(ID, NAME), row(OTHER_ID, "other")]
        self.log: list[tuple[str, str]] = []
        self.queries: list[str] = []
        self.bodies: list[bytes] = []
        self.timeouts: list[dict[str, float]] = []
        self.faults: dict[tuple[str, str, int], Any] = {}

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        call = (request.method, request.url.path)
        self.log.append(call)
        self.queries.append(request.url.query.decode())
        if request.method == "POST":
            self.bodies.append(request.content)
            self.timeouts.append(request.extensions["timeout"])
        fault = self.faults.get((*call, self.log.count(call)))
        if fault is not None:
            answered: httpx.Response = await fault(request)
            return answered
        if call == LIST:
            return httpx.Response(200, json=self.rows)
        if request.method == "GET" and request.url.path.endswith("/json"):
            return httpx.Response(200, json=self.found)
        if call == RESTART:
            self.restart()
            return httpx.Response(204)
        return httpx.Response(404, json={"message": "page not found"})

    def restart(self) -> None:
        self.found["State"]["StartedAt"] = NEW

    @property
    def writes(self) -> list[tuple[str, str]]:
        return [call for call in self.log if call[0] != "GET"]


class Context:
    """What the harness gives ``plan`` and ``apply``."""

    def __init__(
        self,
        app: FakeDocker,
        restarts: Restarts,
        planned: Plan | None = None,
        base: str = BASE,
    ) -> None:
        self.app, self.base, self._restarts = app, base, restarts
        kind = KINDS["docker"]
        assert kind.request_list is not None
        self.reads = RequestList(
            "docker",
            tuple(kind.request_list.rule(name) for name in RESTART_CONTAINER.plan_reads),
        )
        self.sender: WriteClient | None = None
        if planned is not None:
            self.sender = WriteClient(
                INSTANCE,
                base,
                WriteList("docker", (action.RESTART,)),
                check=lambda: None,
                expected=action.expected_request(planned),
                transport=httpx.MockTransport(app),
            )

    def instances(self, kind: str) -> list[str]:
        return [INSTANCE] if kind == "docker" else []

    def friendly_names(self, kind: str) -> dict[str, str]:
        return {}

    def client(self, instance: str) -> ServiceClient:
        return ServiceClient(
            instance, self.base, self.reads, transport=httpx.MockTransport(self.app)
        )

    def options(self, instance: str) -> BaseModel:
        return KINDS["docker"].schema.options()

    def tags(self, instance: str) -> Tags:
        return Tags()

    def restarts(self, instance: str) -> Restarts:
        return self._restarts

    def media_server(self, container: str) -> MediaServer:
        return MediaServer()

    def other_instances(self, kind: str) -> list[str]:
        return []

    def other_client(self, instance: str) -> ServiceClient:
        raise AssertionError("this action reads no other app")

    def writer(self, instance: str) -> WriteSender:
        assert self.sender is not None
        return self.sender


def listed(*names: str, safe: bool = True, essential: tuple[str, ...] = ()) -> Restarts:
    found = frozenset(names or (NAME,))
    return Restarts(found, found if safe else frozenset(), frozenset(essential))


@pytest.fixture
def anyio_backend() -> str:
    return "asyncio"


@pytest.fixture(autouse=True)
def own(monkeypatch: pytest.MonkeyPatch) -> dict[str, OwnContainer]:
    """The tests say where MCParr runs; the machine that runs them is not asked."""
    said = {"own": NOT_IN_A_CONTAINER}
    monkeypatch.setattr(action, "read_own_container", lambda: said["own"])
    monkeypatch.setattr(action, "LOOK_SECONDS", 0.0)
    return said


def arguments(**changed: Any) -> RestartInput:
    return RestartInput(**{"container": NAME, **changed})


async def planned(
    app: FakeDocker, restarts: Restarts | None = None, base: str = BASE, **changed: Any
) -> Plan:
    context = Context(app, listed() if restarts is None else restarts, base=base)
    return await action.plan(context, arguments(**changed))


async def refused(
    app: FakeDocker, restarts: Restarts | None = None, base: str = BASE, **changed: Any
) -> PlanRefused:
    with pytest.raises(PlanRefused) as caught:
        await planned(app, restarts, base, **changed)
    assert app.writes == []
    for secret in ("fake-password-0000", "fake-label-0000", "/srv/fake"):
        assert secret not in str(caught.value)
    return caught.value


async def applied(app: FakeDocker, plan: Plan) -> Any:
    return await action.apply(Context(app, listed(), plan), plan)


# --- what the action is -------------------------------------------------------------------------


def test_what_the_spec_says_of_it() -> None:
    assert RESTART_CONTAINER in shipped.ACTIONS
    assert RESTART_CONTAINER.cls is ActionClass.LOCAL
    assert RESTART_CONTAINER.effects == frozenset()
    assert RESTART_CONTAINER.confirmed_by is Confirmer.PERSON
    assert RESTART_CONTAINER.owner_may_delegate is True
    assert RESTART_CONTAINER.idempotent is False
    assert RESTART_CONTAINER.plan_reasons == {PersonReason.NOT_SAFE_TO_RESTART}
    schema = RESTART_CONTAINER.input_schema
    assert set(schema["properties"]) == {"instance", "container", "dry_run", "confirm_token"}
    assert set(schema["required"]) == {"container"}
    assert "may contact trackers or indexers or scan" in RESTART_CONTAINER.description


@pytest.mark.parametrize(
    "changed",
    [
        {"container": ""},
        {"container": "a/b"},
        {"container": "../x"},
        {"container": "-x"},
        {"container": "a" * 129},
        {"t": 1},
        {"signal": "SIGKILL"},
    ],
)
def test_arguments_it_does_not_take(changed: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        arguments(**changed)


def test_the_request_is_a_post_with_no_query_and_no_body() -> None:
    writes = WriteList("docker", (action.RESTART,))
    built = build_write_request(writes, action.RESTART.name, BASE, path={"name": NAME})
    assert (built.method, str(built.url), built.content) == (
        "POST",
        f"{BASE}/containers/{NAME}/restart",
        b"",
    )
    for extra in ({"t": 1}, {"signal": "SIGKILL"}):
        with pytest.raises(Exception, match="does not take that query"):
            build_write_request(writes, action.RESTART.name, BASE, path={"name": NAME}, query=extra)


async def test_the_plan_reads_twice_and_says_what_would_change() -> None:
    app = FakeDocker()
    plan = await planned(app)
    assert app.log == [INSPECT, LIST]
    assert app.queries == ["", "all=true"]
    assert plan.changes == (Change("restarted", False, True),)
    assert plan.target.identity == "container:sonarr"
    assert plan.target.title == NAME
    assert plan.facts == {
        "name": NAME,
        "id": ID,
        "started": OLD,
        "stop": None,
    }
    assert plan.person_reasons == frozenset()
    assert "trackers" in action.meaning(plan)
    for secret in ("fake-password-0000", "fake-label-0000", "/srv/fake", "198.51.100.7"):
        assert secret not in repr(plan) + action.meaning(plan)


async def test_a_container_that_is_not_marked_safe_needs_a_person() -> None:
    plan = await planned(FakeDocker(), listed(safe=False))
    assert plan.person_reasons == {PersonReason.NOT_SAFE_TO_RESTART}


# --- what it refuses ----------------------------------------------------------------------------


async def test_a_name_that_is_not_listed_is_refused_before_anything_is_read() -> None:
    app = FakeDocker()
    assert (await refused(app, listed("radarr"))).code == "not_restartable"
    assert (await refused(app, Restarts())).code == "not_restartable"
    assert (await refused(app, listed("Sonarr"))).code == "not_restartable"
    assert app.log == []


@pytest.mark.parametrize(
    ("docker", "place", "names"),
    [
        (
            {"main": {"restartable": ["sonarr"], "essential": ["my db"]}},
            "writes.docker.main.essential",
            ("my db",),
        ),
        (
            {"main": {"restartable": ["sonarr", "radarr\u200b"]}},
            "writes.docker.main.restartable",
            ("radarr\\u200B",),
        ),
        (
            {"main": {"safe_to_bounce": "sonarr"}},
            "writes.docker.main.safe_to_bounce",
            (),
        ),
        ({"main": {"restartible": ["sonarr"]}}, "writes.docker.main", ()),
        ({"main": ["sonarr"]}, "writes.docker.main", ()),
        (["sonarr"], "writes.docker", ()),
    ],
    ids=["essential", "restartable", "not a list", "unknown key", "not a mapping", "section"],
)
async def test_a_list_that_cannot_be_read_is_said_with_its_place(
    docker: object, place: str, names: tuple[str, ...]
) -> None:
    app = FakeDocker()
    instance = Instance(name="main", kind="docker", url=BASE)
    restarts = resolve({"docker": docker}, [instance]).docker["main"]
    refusal = await refused(app, restarts)
    assert refusal.code == "restarts_unread"
    assert f"cannot read {place}, so it restarts nothing there" in refusal.message
    assert "Settings, Changes, or in config.yaml" in refusal.message
    assert "not listed" not in refusal.message
    assert refusal.names == names
    assert app.log == []


async def test_an_essential_container_is_refused() -> None:
    app = FakeDocker()
    found = await refused(app, listed(essential=("SONARR",)))
    assert found.code == "essential"
    # In the words of the settings page.
    assert found.message == (
        "The owner lists this container under Never restart "
        "(Settings, Changes, or writes.docker in config.yaml)."
    )
    page = Path(__file__).parents[2] / "ui" / "src" / "pages" / "ChangeLists.tsx"
    assert 'label: "Never restart"' in page.read_text(encoding="utf-8")
    assert app.log == []


@pytest.mark.parametrize("name", ["abcdef012345", "f" * 64, "ALL"])
async def test_a_name_docker_could_read_as_an_id_is_refused(name: str) -> None:
    app = FakeDocker(inspection(name))
    assert (await refused(app, listed(name), container=name)).code == "id_shaped"
    assert app.log == []


async def test_a_container_of_another_name_is_refused() -> None:
    """``cafe`` is no container's name here, so Docker read it as the start of an id."""
    app = FakeDocker(inspection("postgres-main"))
    assert (await refused(app, listed("cafe"), container="cafe")).code == "name_mismatch"


async def test_a_missing_container_is_refused() -> None:
    app = FakeDocker()

    async def gone(_: httpx.Request) -> httpx.Response:
        return httpx.Response(404, json={"message": "No such container: APPTEXT"})

    app.faults[(*INSPECT, 1)] = gone
    error = await refused(app)
    assert error.code == "not_found"
    assert "APPTEXT" not in str(error)


@pytest.mark.parametrize("path", [INSPECT, LIST])
async def test_a_read_that_fails_is_the_clients_error(path: tuple[str, str]) -> None:
    app = FakeDocker()

    async def broken(_: httpx.Request) -> httpx.Response:
        return httpx.Response(403, content=b"Forbidden")

    app.faults[(*path, 1)] = broken
    with pytest.raises(ServiceError):
        await planned(app)
    assert app.writes == []


def change(**paths: Any) -> dict[str, Any]:
    """The inspection with values replaced, each named as ``Section__Key``."""
    found = inspection()
    for path, value in paths.items():
        *sections, key = path.split("__")
        place = found
        for section in sections:
            place = place[section]
        place[key] = value
    return found


def mounted(source: str, destination: str = "/inside") -> dict[str, Any]:
    return change(Mounts=[{"Type": "bind", "Source": source, "Destination": destination}])


@pytest.mark.parametrize(
    "found",
    [
        mounted("/var/run/docker.sock"),
        mounted("/run/docker.sock"),
        mounted("//var/run/docker.sock"),
        mounted("/run/user/1000/docker.sock"),
        mounted("/run/podman/podman.sock"),
        mounted("/srv/fake/docker.sock.raw"),
        mounted("/srv/fake/thing", "/var/run/docker.sock"),
        mounted("/var/run"),
        mounted("/var/run/"),
        mounted("/run"),
        mounted("/var"),
        mounted("/"),
        mounted("/run/user/1000"),
        mounted("/run/user/1000/podman"),
        mounted("/var/run/docker"),
        mounted("/run/podman"),
        mounted("/run/containerd"),
        mounted("/home/fake/.docker"),
        mounted("/Users/fake/.docker/run"),
        mounted("/home/fake/.docker/desktop/"),
        mounted("\\\\.\\pipe\\docker_engine"),
        mounted("//./pipe/dockerDesktopLinuxEngine"),
        mounted("/srv/fake/thing", "\\\\.\\pipe\\docker_engine"),
    ],
)
async def test_a_container_that_mounts_the_socket_is_refused(found: dict[str, Any]) -> None:
    assert (await refused(FakeDocker(found))).code == "docker_socket"


@pytest.mark.parametrize(
    "path",
    ["/var/lib/fake/docker-data", "/srv/fake/.docker-data", "/var/run/fake", "/run/user/1000/bus"],
)
async def test_an_ordinary_mount_is_not_the_socket(path: str) -> None:
    await planned(FakeDocker(mounted(path)))


def publishing(*ports: str) -> dict[str, Any]:
    bindings = [{"HostIp": "127.0.0.1", "HostPort": port} for port in ports]
    return change(
        NetworkSettings__Ports={"1/tcp": None, "2375/tcp": bindings},
    )


@pytest.mark.parametrize(
    ("base", "port"),
    [
        (BASE, "2375"),
        ("http://proxy.example.com:4243", "4243"),
        ("http://192.0.2.20", "80"),
        ("https://192.0.2.20", "443"),
    ],
)
async def test_a_container_that_publishes_the_urls_port_is_refused(base: str, port: str) -> None:
    app = FakeDocker(publishing("9999", port))
    assert (await refused(app, base=base)).code == "own_proxy"


async def test_another_published_port_is_fine() -> None:
    await planned(FakeDocker(publishing("8989")))
    await planned(FakeDocker(change(NetworkSettings__Ports=None)))


@pytest.mark.parametrize("ports", ["x", {"1/tcp": "x"}, {"1/tcp": ["x"]}])
async def test_ports_that_are_not_as_expected_are_refused(ports: object) -> None:
    app = FakeDocker(change(NetworkSettings__Ports=ports))
    assert (await refused(app)).code == "unexpected_answer"


async def test_an_auto_remove_container_is_refused() -> None:
    app = FakeDocker(change(HostConfig__AutoRemove=True))
    assert (await refused(app)).code == "auto_remove"


@pytest.mark.parametrize(
    ("base", "found"),
    [
        ("http://sonarr:2375", inspection()),
        (
            "http://by-service:2375",
            change(Config__Labels={"com.docker.compose.service": "by-service"}),
        ),
        ("http://SONARR.example.com:2375", inspection()),
        (
            "http://socket-proxy:2375",
            change(
                Config__Labels={"com.docker.compose.service": "x"},
                NetworkSettings__Networks={"n": {"Aliases": ["Socket-Proxy"]}},
            ),
        ),
        (
            "http://proxy-name:2375",
            change(NetworkSettings__Networks={"n": {"DNSNames": ["proxy-name"]}}),
        ),
        ("http://proxy-host:2375", change(Config__Hostname="proxy-host")),
        ("http://198.51.100.7:2375", inspection()),
        (
            "http://[2001:db8::7]:2375",
            change(NetworkSettings__Networks={"n": {"GlobalIPv6Address": "2001:db8::7"}}),
        ),
    ],
)
async def test_the_instances_own_proxy_is_refused(base: str, found: dict[str, Any]) -> None:
    assert (await refused(FakeDocker(found), base=base)).code == "own_proxy"


@pytest.mark.parametrize(
    "image",
    [
        "postgres",
        "postgres:16",
        "docker.io/library/postgres@sha256:" + "0" * 64,
        "registry.example.com:5000/x/PostgreSQL:1",
        "ghcr.io/immich-app/postgres:14-vectorchord",
        "tensorchord/pgvecto-rs:pg14",
        "pgvector/pgvector:pg16",
        "postgis/postgis",
        "timescale/timescaledb-ha",
        "mysql/mysql-server:8",
        "lscr.io/linuxserver/mariadb",
        "percona",
        "mongo:7",
        "mongodb/mongodb-community-server",
        "redis:alpine",
        "redis/redis-stack-server",
        "valkey/valkey:8",
        "bitnami/valkey",
        "influxdb:2",
        "docker.elastic.co/elasticsearch/elasticsearch:8.15.0",
    ],
)
async def test_a_database_image_is_refused(image: str) -> None:
    assert (await refused(FakeDocker(change(Config__Image=image)))).code == "database"


@pytest.mark.parametrize(
    "image", ["lscr.io/linuxserver/sonarr", "redis.example.com/x/app", "ghcr.io/postgres/app:1"]
)
async def test_an_image_that_is_no_database_by_its_name(image: str) -> None:
    await planned(FakeDocker(change(Config__Image=image)))


@pytest.mark.parametrize("image", ["sha256:" + "0" * 64, "0" * 64, "a1" * 6, "", None])
async def test_an_image_with_no_name_is_refused(image: object) -> None:
    assert (await refused(FakeDocker(change(Config__Image=image)))).code == "image_unknown"


@pytest.mark.parametrize("mode", [f"container:{ID}", f"container:{ID[:12]}", "container:sonarr"])
async def test_a_container_whose_network_others_use_is_refused(mode: str) -> None:
    app = FakeDocker()
    app.rows.append(row(OTHER_ID, "vpn-user", mode, "exited"))
    assert (await refused(app)).code == "network_used"


@pytest.mark.parametrize(
    "rows",
    [
        [],
        [row(OTHER_ID, "vpn", state="exited")],
        [row("a" * 64, "vpn")],
    ],
)
async def test_a_network_owner_that_is_not_running_is_refused(rows: list[dict[str, Any]]) -> None:
    app = FakeDocker(change(HostConfig__NetworkMode=f"container:{OTHER_ID}"))
    app.rows = [row(ID, NAME, f"container:{OTHER_ID}"), *rows]
    assert (await refused(app)).code == "network_owner"


@pytest.mark.parametrize("named", [OTHER_ID, "vpn"])
async def test_a_network_owner_that_runs_is_fine(named: str) -> None:
    app = FakeDocker(change(HostConfig__NetworkMode=f"container:{named}"))
    app.rows = [row(ID, NAME, f"container:{named}"), row(OTHER_ID, "vpn")]
    await planned(app)


def chain(*modes: tuple[str, str, str]) -> FakeDocker:
    """The target uses the network of ``vpn``; ``modes`` are the others of the list."""
    app = FakeDocker(change(HostConfig__NetworkMode="container:vpn"))
    app.rows = [row(ID, NAME, "container:vpn"), *(row(*one) for one in modes)]
    return app


async def test_a_chain_of_networks_that_ends_in_its_own_is_refused(
    own: dict[str, OwnContainer],
) -> None:
    own["own"] = OwnContainer(inside=True, ids=frozenset({ME}))
    app = chain((OTHER_ID, "vpn", f"container:{ME}"), (ME, "gateway", "bridge"))
    assert (await refused(app)).code == "own_container"


@pytest.mark.parametrize("found", [OwnContainer(inside=True, ids=frozenset({ME}))])
async def test_an_owner_named_that_is_mcparr_is_refused(
    own: dict[str, OwnContainer], found: OwnContainer
) -> None:
    own["own"] = found
    app = chain((ME, "vpn", "bridge"))
    assert (await refused(app)).code == "own_container"


@pytest.mark.parametrize(
    "modes",
    [
        [(OTHER_ID, "vpn", "container:gone")],
        [(OTHER_ID, "vpn", "container:gateway"), (ME, "gateway", "container:vpn")],
    ],
    ids=["owner-missing", "cycle"],
)
async def test_a_chain_of_networks_that_cannot_be_followed_is_refused(
    modes: list[tuple[str, str, str]],
) -> None:
    assert (await refused(chain(*modes))).code == "network_owner"


async def test_a_chain_of_networks_to_a_running_container_is_fine() -> None:
    await planned(chain((OTHER_ID, "vpn", "container:gateway"), (ME, "gateway", "bridge")))


async def test_a_link_to_a_stopped_container_is_refused() -> None:
    app = FakeDocker(change(HostConfig__Links=["/db:/sonarr/db"]))
    app.rows.append(row("a" * 64, "db", state="exited"))
    assert (await refused(app)).code == "link_stopped"
    app.rows[-1] = row("a" * 64, "db")
    await planned(app)


@pytest.mark.parametrize(
    ("state", "code"),
    [
        ({"Running": False, "Status": "exited"}, "not_running"),
        ({"Running": False, "Status": "created"}, "not_running"),
        ({"Running": True, "Status": "removing"}, "not_running"),
        ({"Paused": True, "Status": "paused"}, "busy"),
        ({"Restarting": True, "Status": "restarting"}, "busy"),
    ],
)
async def test_only_a_running_container_is_restarted(state: dict[str, Any], code: str) -> None:
    found = inspection()
    found["State"].update(state)
    assert (await refused(FakeDocker(found))).code == code


# --- MCParr's own container ---------------------------------------------------------------------


@pytest.mark.parametrize(
    "found",
    [
        OwnContainer(inside=True, ids=frozenset({ID})),
        OwnContainer(inside=True, ids=frozenset({ME}), prefix=ID[:12]),
    ],
)
async def test_its_own_container_is_refused(
    own: dict[str, OwnContainer], found: OwnContainer
) -> None:
    own["own"] = found
    assert (await refused(FakeDocker())).code == "own_container"


async def test_an_unknown_own_id_refuses_every_container_before_anything_is_read(
    own: dict[str, OwnContainer],
) -> None:
    own["own"] = OwnContainer(inside=True)
    app = FakeDocker()
    assert (await refused(app)).code == "own_container_unknown"
    assert app.log == []


async def test_a_sibling_of_a_shared_network_is_refused(own: dict[str, OwnContainer]) -> None:
    """Under ``network_mode: container:x`` MCParr finds x's id, not its own: a container that
    uses x's network may be MCParr."""
    own["own"] = OwnContainer(inside=True, ids=frozenset({ME}))
    app = FakeDocker(change(HostConfig__NetworkMode=f"container:{ME}"))
    app.rows = [row(ID, NAME, f"container:{ME}"), row(ME, "vpn")]
    assert (await refused(app)).code == "own_container"


async def test_another_container_is_fine_when_the_own_id_is_known(
    own: dict[str, OwnContainer],
) -> None:
    own["own"] = OwnContainer(inside=True, ids=frozenset({ME}))
    await planned(FakeDocker())


# --- answers that cannot be used ----------------------------------------------------------------


@pytest.mark.parametrize(
    "found",
    [
        change(Id="short"),
        change(Id=None),
        change(State=None),
        change(Config=None),
        change(HostConfig=None),
        change(HostConfig__AutoRemove=None),
        change(HostConfig__NetworkMode=5),
        change(HostConfig__Links="x"),
        change(HostConfig__Links=[5]),
        change(Mounts="x"),
        change(Mounts=["x"]),
        change(State__Running="true"),
        change(State__Paused=None),
        change(State__StartedAt="soon"),
        change(State__StartedAt="2030-01-01T00:00:00"),
        change(Config__StopTimeout="10"),
    ],
)
async def test_an_inspection_that_is_not_as_expected_is_refused(found: dict[str, Any]) -> None:
    assert (await refused(FakeDocker(found))).code == "unexpected_answer"


@pytest.mark.parametrize(
    "rows",
    [
        {},
        ["x"],
        [{"Id": ID, "Names": ["/a"], "State": "running"}],
        [{"Id": ID, "Names": "/a", "State": "running", "HostConfig": {}}],
        [{"Id": ID, "Names": ["/a"], "State": "running", "HostConfig": {"NetworkMode": 1}}],
    ],
)
async def test_a_list_that_is_not_as_expected_is_refused(rows: Any) -> None:
    app = FakeDocker()
    app.rows = rows
    assert (await refused(app)).code == "unexpected_answer"


# --- the send and the read back -----------------------------------------------------------------


@pytest.mark.parametrize(
    ("stop", "wait"), [(None, 60), (0, 30), (10, 40), (150, 180), (900, 180), (-1, 180)]
)
async def test_the_wait_follows_the_stop_timeout(stop: int | None, wait: int) -> None:
    app = FakeDocker(change(Config__StopTimeout=stop))
    plan = await planned(app)
    assert action.expected_request(plan).wait == wait
    await applied(app, plan)
    assert app.timeouts[0]["read"] == wait
    assert app.timeouts[0]["connect"] < wait
    long = stop is not None and (stop < 0 or stop + 30 > 180)
    assert ("longer to stop" in action.meaning(plan)) is long


async def test_a_restart_is_sent_once_and_read_back() -> None:
    app = FakeDocker()
    plan = await planned(app)
    result = await applied(app, plan)
    assert result.outcome is Outcome.APPLIED
    assert result.notes == ()
    assert app.writes == [RESTART]
    assert app.bodies == [b""]
    assert app.queries == ["", "all=true", "", ""]


def fail(status: int, *, stops: bool = False, restarts: bool = False) -> Any:
    def install(app: FakeDocker) -> None:
        async def fault(_: httpx.Request) -> httpx.Response:
            if restarts:
                app.restart()
            if stops:
                app.found["State"].update({"Running": False, "Status": "exited"})
            return httpx.Response(status, json={"message": "APPTEXT"})

        app.faults[(*RESTART, 1)] = fault

    return install


def cut(*, restarts: bool) -> Any:
    def install(app: FakeDocker) -> None:
        async def fault(request: httpx.Request) -> httpx.Response:
            if restarts:
                app.restart()
            raise httpx.ReadTimeout("fake: cut", request=request)

        app.faults[(*RESTART, 1)] = fault

    return install


async def after(install: Any) -> tuple[FakeDocker, Any]:
    app = FakeDocker()
    plan = await planned(app)
    install(app)
    result = await applied(app, plan)
    assert app.writes == [RESTART]
    return app, result


async def test_a_cut_answer_is_judged_by_a_newer_start() -> None:
    app, result = await after(cut(restarts=True))
    # One look for the plan and one after: the newer start ends the looking.
    assert app.log.count(INSPECT) == 2
    assert result.outcome is Outcome.APPLIED
    assert result.proven


async def test_a_cut_answer_with_the_same_start_stays_unknown_after_a_few_looks() -> None:
    app, result = await after(cut(restarts=False))
    assert result.outcome is Outcome.UNKNOWN
    assert not result.proven
    assert result.notes == (action._SAME_START,)
    assert app.log.count(INSPECT) == 1 + action.LOOKS


async def test_a_refusal_after_the_stop_says_what_was_read_back() -> None:
    app, result = await after(fail(400, stops=True))
    assert result.outcome is Outcome.UNKNOWN
    assert result.notes == (action._STOPPED,)
    assert app.log.count(INSPECT) == 2


async def test_a_server_error_after_the_stop_says_what_was_read_back() -> None:
    _, result = await after(fail(500, stops=True))
    assert result.outcome is Outcome.UNKNOWN
    assert result.notes == (action._STOPPED,)


def left(state: dict[str, Any], count: int = 0) -> Any:
    def install(app: FakeDocker) -> None:
        async def fault(_: httpx.Request) -> httpx.Response:
            app.restart()
            app.found["State"].update(state)
            app.found["RestartCount"] = count
            return httpx.Response(204)

        app.faults[(*RESTART, 1)] = fault

    return install


@pytest.mark.parametrize(
    ("state", "note"),
    [
        ({"Running": False, "Status": "exited"}, action._STOPPED),
        ({"Running": True, "Restarting": True, "Status": "restarting"}, action._LOOPING),
    ],
)
async def test_a_container_that_does_not_stay_up_is_said_plainly(
    state: dict[str, Any], note: str
) -> None:
    _, result = await after(left(state))
    assert result.outcome is Outcome.DRIFT
    assert result.observed == (Change("running", True, False),)
    assert result.notes == (note,)


@pytest.mark.parametrize(
    ("health", "note"), [("unhealthy", action._UNHEALTHY), ("starting", action._STARTING)]
)
async def test_health_is_said_and_not_judged(health: str, note: str) -> None:
    _, result = await after(left({"Health": {"Status": health}}))
    assert result.outcome is Outcome.APPLIED
    assert result.notes == (note,)


async def test_a_policy_restart_after_it_is_said() -> None:
    _, result = await after(left({}, count=2))
    assert result.outcome is Outcome.APPLIED
    assert result.notes == (action._AGAIN,)


@pytest.mark.parametrize(
    ("answer", "outcome", "note"),
    [
        (httpx.Response(404), Outcome.UNKNOWN, action._GONE),
        (httpx.Response(403), Outcome.APPLIED_UNVERIFIED, None),
        (httpx.Response(200, content=b"no"), Outcome.APPLIED_UNVERIFIED, None),
        (httpx.Response(200, json={"Id": OTHER_ID}), Outcome.UNKNOWN, action._ANOTHER),
    ],
)
async def test_a_read_back_that_fails(
    answer: httpx.Response, outcome: Outcome, note: str | None
) -> None:
    app = FakeDocker()
    plan = await planned(app)

    async def fault(_: httpx.Request) -> httpx.Response:
        return copy.copy(answer)

    app.faults[(*INSPECT, 2)] = fault
    result = await applied(app, plan)
    assert result.outcome is outcome
    assert result.notes == (() if note is None else (note,))
    assert app.writes == [RESTART]


async def test_a_request_that_never_left_is_not_read_back() -> None:
    app = FakeDocker()
    plan = await planned(app)

    async def unreachable(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("fake: no route", request=request)

    app.faults[(*RESTART, 1)] = unreachable
    with pytest.raises(ServiceError):
        await applied(app, plan)
    assert app.log.count(INSPECT) == 1


@pytest.mark.parametrize(
    "broken",
    [
        {"name": 5},
        {"id": None},
        {"started": "soon"},
        {"stop": "1"},
        {"name": "radarr"},
    ],
)
async def test_a_plan_that_does_not_hold_together_sends_nothing(broken: dict[str, Any]) -> None:
    plan = await planned(FakeDocker())
    odd = Plan(target=plan.target, changes=plan.changes, facts={**plan.facts, **broken})
    with pytest.raises(ValueError, match="no restart"):
        action.expected_request(odd)


async def test_a_wait_above_the_deadline_is_waited_for() -> None:
    """A slow stop takes longer than the client's own time for a request."""

    async def slow(_: httpx.Request) -> httpx.Response:
        await anyio.sleep(0.3)
        return httpx.Response(204)

    sender = WriteClient(
        INSTANCE,
        BASE,
        WriteList("docker", (action.RESTART,)),
        check=lambda: None,
        expected=ExpectedRequest(rule=action.RESTART.name, path={"name": NAME}, wait=2.0),
        timeout=0.1,
        deadline=0.1,
        transport=httpx.MockTransport(slow),
    )
    answered = await sender.send(action.RESTART.name, path={"name": NAME})
    assert answered.status == 204


@pytest.mark.parametrize("wait", [0, -1, 301, float("nan"), float("inf")])
def test_a_wait_out_of_bounds_builds_no_client(wait: float) -> None:
    with pytest.raises(ValueError, match="waits at most"):
        WriteClient(
            INSTANCE,
            BASE,
            WriteList("docker", (action.RESTART,)),
            check=lambda: None,
            expected=ExpectedRequest(rule=action.RESTART.name, path={"name": NAME}, wait=wait),
        )
