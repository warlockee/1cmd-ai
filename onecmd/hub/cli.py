"""`1cmd` on the hub host: ssh to machines through the hub's local proxy.

  1cmd connect <machine> [port]   raw bridge on stdio (ssh ProxyCommand)
  1cmd ssh <machine> [ssh args]   ssh to a machine (sets the ProxyCommand)
  1cmd ls                         list machines the hub knows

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


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv and argv[0] == "connect" and len(argv) >= 2:
        return connect(argv[1], int(argv[2]) if len(argv) > 2 else 22)
    if argv and argv[0] == "ssh" and len(argv) >= 2:
        self = os.path.abspath(sys.argv[0])
        proxy = f"{self} connect %h"
        os.execvp("ssh", ["ssh", "-o", f"ProxyCommand={proxy}",
                          "-o", "StrictHostKeyChecking=accept-new", *argv[1:]])
    if argv and argv[0] == "ls":
        print("Run .machines in Telegram for the list.")
        return 0
    sys.stderr.write(__doc__.strip() + "\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
