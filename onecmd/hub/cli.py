"""`1cmd` on the hub host: ssh to machines through the hub's local proxy.

  1cmd connect <machine> [port]   raw bridge on stdio (ssh ProxyCommand)
  1cmd ssh [user@]<machine> [ssh args]
                                  ssh to a machine; the user defaults to the
                                  one its agent runs as
  1cmd ls                         list machines, their login user and state

connect speaks to 127.0.0.1 only; it carries no credentials. ssh still
authenticates with your own keys against the machine's sshd.
"""
from __future__ import annotations

import os
import select
import socket
import sys

PROXY_HOST = os.environ.get("ONECMD_PROXY_HOST", "127.0.0.1")
PROXY_PORT = int(os.environ.get("ONECMD_PROXY_PORT", "8788"))


def connect(name: str, port: int = 22) -> int:
    if name.startswith("m-"):      # ssh config Host m-* passes the whole hostname
        name = name[2:]
    try:
        sock = socket.create_connection((PROXY_HOST, PROXY_PORT), timeout=20)
    except OSError as e:
        sys.stderr.write(f"1cmd: cannot reach the hub proxy at {PROXY_HOST}:{PROXY_PORT}: {e}\n")
        return 1
    sock.sendall(f"{name} {port}\n".encode())
    sock.settimeout(None)
    out = sys.stdout.buffer
    try:
        while True:
            r, _, _ = select.select([sock, sys.stdin.buffer], [], [])
            if sock in r:
                data = sock.recv(65536)
                if not data:
                    break
                if data.startswith(b"\x00onecmd: "):     # a hub status line, not stream data
                    sys.stderr.write(data[1:].decode("utf-8", "replace"))
                    return 1
                out.write(data)
                out.flush()
            if sys.stdin.buffer in r:
                data = os.read(sys.stdin.buffer.fileno(), 65536)
                if not data:
                    break
                sock.sendall(data)
    except (OSError, KeyboardInterrupt):
        pass
    finally:
        sock.close()
    return 0


def _machines():
    from onecmd.hub.machines import Registry
    db = os.path.join(os.path.expanduser("~"), ".1cmd", "machines.sqlite")
    if not os.path.exists(db):
        return []
    return Registry(db).list()


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "connect" and len(argv) >= 2:
        return connect(argv[1], int(argv[2]) if len(argv) > 2 else 22)
    if argv and argv[0] == "ssh" and len(argv) >= 2:
        target, rest = argv[1], argv[2:]
        user, _, name = target.rpartition("@")
        name = name[2:] if name.startswith("m-") else name
        if not user:
            m = next((m for m in _machines() if m.name == name), None)
            if m is None:
                sys.stderr.write(f"1cmd: no machine named {name!r} (see: 1cmd ls)\n")
                return 1
            user = m.inventory.get("user") or ""
        # Host m-* in ~/.ssh/config supplies the ProxyCommand and the fleet key.
        dest = f"{user}@m-{name}" if user else f"m-{name}"
        os.execvp("ssh", ["ssh", dest, *rest])
    if argv and argv[0] == "ls":
        import time
        now = time.time()
        for m in _machines():
            state = "online" if m.online(now) else "offline"
            print(f"{m.name:<20} {m.inventory.get('user') or '?':<10} {state}"
                  + ("  (access off)" if not m.exec_ok else ""))
        return 0
    sys.stderr.write(__doc__.strip() + "\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
