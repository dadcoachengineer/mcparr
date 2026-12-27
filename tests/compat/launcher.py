"""Runs one release of MCParr as ``mcparr`` does, in a child process of the compat tests.

``python -P launcher.py <arguments of mcparr>``, with ``PYTHONPATH`` at that release's ``src``.
What differs from the command itself, all of it set by the environment:

- ``COMPAT_SRC``: the folder MCParr must be imported from, so that a release is never run by
  accident as the one installed.
- ``COMPAT_PORT_FILE``: the server listens on a port the system picks, on the address it would
  use anyway, and writes its number there once the socket is open.
- ``COMPAT_FAKE_RANDOMNESS``: tokens and keys are made of a counter, so that the fixtures hold
  only values that are plainly made up.
- ``COMPAT_END_WITH_STDIN``: standard input is a pipe from the test, and the process ends when
  the pipe closes, so that a server is not left behind by a test process that was killed.

An audit hook refuses a connection, a datagram or a look-up of a name through Python's
``socket`` module for anything but this machine. A name given straight to ``connect`` or
``sendto`` is looked up before the hook hears of it: MCParr asks ``getaddrinfo`` first.
"""

from __future__ import annotations

import ipaddress
import itertools
import os
import secrets
import socket
import sys
import threading
from collections.abc import Sequence
from pathlib import Path

# The audit events that name another machine, and where in their arguments.
_HOST_FIRST = ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr")
_ADDRESS_SECOND = ("socket.connect", "socket.sendto", "socket.sendmsg")


def _is_local(host: object) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if host in (None, "", "localhost"):
        return True
    try:
        return ipaddress.ip_address(str(host).split("%")[0]).is_loopback
    except ValueError:  # a name, whatever it starts with
        return False


def _local_only(event: str, args: tuple[object, ...]) -> None:
    host: object = None
    if event in _HOST_FIRST:
        host = args[0]
    elif event in _ADDRESS_SECOND and isinstance(args[1], tuple):
        host = args[1][0]
    elif event == "socket.getnameinfo" and isinstance(args[0], tuple):
        host = args[0][0]
    if not _is_local(host):
        raise RuntimeError("a compat test must not reach the network")


def _end_with_stdin() -> None:
    def watch() -> None:
        while os.read(0, 4096):
            pass
        os._exit(1)

    threading.Thread(target=watch, daemon=True).start()


def _fake_randomness() -> None:
    count = itertools.count(1)

    def token_bytes(nbytes: int | None = None) -> bytes:
        size = nbytes or 32
        return f"fake-{next(count):04d}-".encode().ljust(size, b"0")[:size]

    def token_urlsafe(nbytes: int | None = None) -> str:
        return f"fake-value-{next(count):04d}-".ljust((nbytes or 32) * 4 // 3, "0")

    def token_hex(nbytes: int | None = None) -> str:
        return token_bytes(nbytes).hex()

    def choice(sequence: Sequence[str]) -> str:
        return sequence[next(count) % len(sequence)]

    secrets.token_bytes = token_bytes
    secrets.token_urlsafe = token_urlsafe
    secrets.token_hex = token_hex
    secrets.choice = choice  # type: ignore[assignment]


def main() -> int:
    sys.addaudithook(_local_only)
    if os.environ.get("COMPAT_END_WITH_STDIN"):
        _end_with_stdin()
    if os.environ.get("COMPAT_FAKE_RANDOMNESS"):
        _fake_randomness()

    import mcparr
    from mcparr import cli

    source = Path(os.environ["COMPAT_SRC"]).resolve()
    if not Path(mcparr.__file__).resolve().is_relative_to(source):
        raise RuntimeError(f"MCParr was imported from {mcparr.__file__}, not from {source}")

    port_file = os.environ.get("COMPAT_PORT_FILE")
    if port_file:
        real = cli.listen

        def listen(bind: str, port: int) -> socket.socket:
            sock = real(bind, 0)
            beside = Path(f"{port_file}.new")
            beside.write_text(str(sock.getsockname()[1]), encoding="ascii")
            beside.replace(port_file)
            return sock

        cli.listen = listen

    return cli.main(sys.argv[1:])


if __name__ == "__main__":
    sys.exit(main())
