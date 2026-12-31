# A socket proxy that allows a restart

`docker_restart_container` needs a socket proxy that passes one POST: the restart of the
containers you name. This page sets one up with
[wollomatic/socket-proxy](https://github.com/wollomatic/socket-proxy) (MIT). Its behavior as
described here was read in its source at release 1.14.0. MCParr's tests run no proxy, so
[test yours](#test-what-it-refuses) before you switch the action on.

**Do not give POST to the read proxy of [docs/services.md](services.md)**
(Tecnativa/docker-socket-proxy with `CONTAINERS=1`, `POST=0`). With `POST=1` and `CONTAINERS=1`
it passes every POST under `/containers`, creating a container included. Its `ALLOW_RESTARTS`
allows stop and kill as well as restart, for any name
([its rules, v0.6.0](https://github.com/Tecnativa/docker-socket-proxy/blob/v0.6.0/system_files/usr/local/etc/haproxy/haproxy.cfg.template)).

## Which proxy to run

- **One proxy (simplest):** wollomatic takes the place of your read proxy. You keep one Docker
  instance, and change its URL if the proxy's name changes.
- **A second one:** your read proxy stays as it is, and you add a second Docker instance for
  restarts. `docker_containers` then works on both, your assistant has to name the instance, and
  `docker_logs` works on the read instance. With two Docker instances, `docker_containers`,
  `docker_container` and `docker_logs` need the instance's name. Scripts and scheduled jobs that
  call them without it start to fail.

The example has two containers that may be restarted, `sonarr` and `radarr`. Use your own names,
and put a `\` before each dot in a name (`my\.app`).

```yaml
services:
  restart-proxy:
    image: wollomatic/socket-proxy:1.14.0
    container_name: restart-proxy # `essential` below matches container names
    command:
      - -listenip=0.0.0.0
      - -allowfrom=mcparr
      - -allowGET=(/version|/containers/json|/containers/[a-zA-Z0-9][a-zA-Z0-9_.-]*/json)
      - -allowPOST=/containers/(sonarr|radarr)/restart
    user: "65534:999" # the second number is your host's docker group: getent group docker
    volumes:
      - /var/run/docker.sock:/var/run/docker.sock:ro
    read_only: true
    cap_drop: [ALL]
    security_opt: [no-new-privileges]
    restart: unless-stopped
    networks: [restart]

  mcparr:
    # ... your MCParr service as it is, plus this network
    networks: [default, restart]

networks:
  restart:
    internal: true
```

For **one proxy**, so that `docker_logs` keeps working, use this `-allowGET` instead:

```text
-allowGET=(/version|/containers/json|/containers/[a-zA-Z0-9][a-zA-Z0-9_.-]*/(json|logs))
```

The proxy adds `^` and `$` around each pattern, so alternatives have to be inside `( )`. Set no
other `-allow` option. Publish no port.

### What it reads

| Request | For |
| --- | --- |
| `GET /version` | the instance's status check |
| `GET /containers/json` | `docker_containers`, and the preview's check of shared networks |
| `GET /containers/{name}/json` | the preview and the check after a restart, `docker_container`, `stack_timeline` |
| `GET /containers/{name}/logs` | `docker_logs` alone; not needed on a second proxy |
| `POST /containers/{name}/restart` | the restart, for the names in the pattern |

An inspection (`.../json`) holds a container's environment, which can hold passwords. MCParr
does not return it, but whoever reaches the proxy can read it.

## Who may connect

The proxy has no password. `-allowfrom=mcparr` admits the address that the name `mcparr` has at
the time of the request, and the `internal` network with no published port keeps everything else
away. Put nothing else on that network.

## Add it to MCParr

In the web interface, add a Docker instance (or edit the one you have) with the URL
`http://restart-proxy:2375`. Then list its containers under **Settings, Changes**. Or add this to
`config.yaml` in MCParr's data folder, keeping what is already under `writes`, and restart MCParr.
`docker-restart` is the instance's name.

```yaml
writes:
  docker:
    docker-restart:
      restartable: [sonarr, radarr]
      safe_to_bounce: [sonarr]
      essential: [mcparr, restart-proxy]
```

What each list does is in [Changes](changes.md#tags-and-containers). **Never restart**
(`essential`) matches container names, so name the proxy and MCParr by what `docker ps` shows.

Then switch the action on as in [Changes](changes.md#restarting-a-container).

## Test what it refuses

Test with a throwaway container, so that a wrong pattern cannot stop an app you use:

```sh
docker run -d --name restart-test alpine sleep 3600
```

Add `restart-test` to the `-allowPOST` names, recreate the proxy, and run this from MCParr's
container:

```sh
docker exec -i mcparr python - <<'PY'
import urllib.error, urllib.request

BASE = "http://restart-proxy:2375"
for method, path in [
    ("POST", "/containers/restart-test/stop"),
    ("POST", "/containers/restart-test/kill"),
    ("POST", "/containers/no-such-container/restart"),
    ("POST", "/containers/create"),
    ("DELETE", "/containers/restart-test"),
    ("POST", "/containers/restart-test/restart"),
]:
    try:
        status = urllib.request.urlopen(urllib.request.Request(BASE + path, method=method)).status
    except urllib.error.HTTPError as error:
        status = error.code
    print(status, method, path)
PY
```

Stop, kill, the other name and create must answer `403`, `DELETE` `405`, and the last line `204`.
A `404` for `no-such-container` means the pattern let another name through to Docker. Afterward
take `restart-test` out of the pattern, recreate the proxy and `docker rm -f restart-test`.

## What the proxy does not check

- **The query string and the body.** Whoever can reach the proxy can add `?signal=SIGKILL` or
  `?t=0` to an allowed restart, so that the app is killed without time to save. MCParr sends
  neither, and no body.
- **What a name stands for.** Docker takes a name, or the start of an id. If no container has the
  name in your pattern, and the name is made of the letters a to f and digits only, Docker can
  restart another one whose id starts so. MCParr compares the name Docker reports before it
  restarts; the proxy does not.
- **Who is behind the request.** It sees an address, not a user.

The socket stays powerful: read only on the mount does not limit what can be asked through it.
