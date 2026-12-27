"""The launcher's two guards: nothing but this machine, and no server left behind."""

from __future__ import annotations

import os
import signal
import socket
import subprocess
import sys
import time
from pathlib import Path

from compat.releases import PATIENCE, ROOT

# The second hook stops what the first let through, so that nothing is ever sent or looked up,
# also when the first is broken.
ATTEMPTS = """
import socket, sys
from compat.launcher import _local_only

def stop(event, args):
    if event.startswith("socket.") and event != "socket.__new__":
        raise OSError("let through")

sys.addaudithook(_local_only)
sys.addaudithook(stop)
tcp = socket.socket()
udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
attempts = {
    "connect": lambda: tcp.connect(("192.0.2.1", 9)),
    "name-like-loopback": lambda: socket.getaddrinfo("127.example.com", 9),
    "sendto": lambda: udp.sendto(b"x", ("192.0.2.1", 9)),
    "sendmsg": lambda: udp.sendmsg([b"x"], [], 0, ("192.0.2.1", 9)),
    "getaddrinfo": lambda: socket.getaddrinfo("example.com", 9),
    "getaddrinfo-bytes": lambda: socket.getaddrinfo(b"example.com", 9),
    "gethostbyname": lambda: socket.gethostbyname("example.com"),
    "gethostbyaddr": lambda: socket.gethostbyaddr("192.0.2.1"),
    "getnameinfo": lambda: socket.getnameinfo(("192.0.2.1", 9), 0),
    "local-connect": lambda: tcp.connect(("127.0.0.1", 9)),
    "local-getaddrinfo": lambda: socket.getaddrinfo("localhost", 9),
    "local-v6": lambda: socket.getaddrinfo("::1", 9),
}
for name, attempt in attempts.items():
    try:
        attempt()
    except RuntimeError:
        print(name, "refused")
    except OSError:
        print(name, "let-through")
"""


def _environment() -> dict[str, str]:
    path = os.pathsep.join([str(ROOT / "tests"), str(ROOT / "src")])
    return {**os.environ, "PYTHONPATH": path, "PYTHONDONTWRITEBYTECODE": "1"}


def test_the_hook_refuses_every_way_off_this_machine() -> None:
    done = subprocess.run(
        [sys.executable, "-P", "-c", ATTEMPTS],
        env=_environment(),
        capture_output=True,
        text=True,
        check=True,
        timeout=PATIENCE,
    )
    found = dict(line.split() for line in done.stdout.splitlines())
    assert len(found) == 12
    assert found == {
        name: "let-through" if name.startswith("local-") else "refused" for name in found
    }


# A test process as far as the server can tell: it starts one and waits.
PARENT = """
import sys
from pathlib import Path
from compat.releases import this_release

with this_release().serve(Path(sys.argv[1])) as server:
    print(server.pid, server.port, flush=True)
    sys.stdin.read()
"""


def _answers(port: int) -> bool:
    try:
        socket.create_connection(("127.0.0.1", port), timeout=PATIENCE).close()
    except ConnectionError:
        return False
    return True


def test_a_server_ends_with_a_test_process_that_is_killed(tmp_path: Path) -> None:
    data = tmp_path / "data"
    data.mkdir(mode=0o700)
    parent = subprocess.Popen(
        [sys.executable, "-P", "-c", PARENT, str(data)],
        env=_environment(),
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        text=True,
    )
    server, gone = 0, False
    try:
        assert parent.stdout is not None
        server, port = (int(part) for part in parent.stdout.readline().split())
        assert _answers(port)
        parent.send_signal(signal.SIGTERM)
        assert parent.wait(PATIENCE) == -signal.SIGTERM
        deadline = time.monotonic() + PATIENCE / 2
        while _answers(port):
            assert time.monotonic() < deadline, "the server outlived the test process"
            time.sleep(0.02)
        gone = True
    finally:
        if parent.poll() is None:
            parent.kill()
            parent.wait(PATIENCE)
        if server and not gone:
            os.kill(server, signal.SIGKILL)
