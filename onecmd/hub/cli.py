"""`1cmd` on the hub host: ssh to machines through the hub's local proxy.

  1cmd connect <machine> [port]   raw bridge on stdio (ssh ProxyCommand)
  1cmd ssh [user@]<machine> [ssh args]
                                  ssh to a machine; the user defaults to the
                                  one its agent runs as
  1cmd ls [label] [--json]        the pool right now: free GPUs and their memory,
                                  CPU, free memory and disk, labels
  1cmd run --on <machine> [--gpu 0,1] -- <command>
                                  run the command on that machine; --gpu sets
                                  CUDA_VISIBLE_DEVICES to the GPUs you name
  1cmd mcp                        the same as MCP tools on stdio, for any agent

Usage is as of each machine's last check-in (every 30 s). Nothing is scheduled
for you: you say which machine and which GPUs.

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


def _registry():
    from onecmd.hub.machines import Registry
    db = os.environ.get("ONECMD_MACHINES_DB") or os.path.join(os.path.expanduser("~"), ".1cmd", "machines.sqlite")
    return Registry(db) if os.path.exists(db) else None


def _machines():
    reg = _registry()
    return reg.list() if reg else []


def parse_gpus(text: str) -> list[int] | None:
    """'0,1' -> [0, 1]; None if it is not a list of GPU indices."""
    try:
        idx = [int(x) for x in str(text).replace(" ", "").split(",") if x != ""]
    except ValueError:
        return None
    return idx if idx and all(0 <= i < 64 for i in idx) and len(set(idx)) == len(idx) else None


def find(reg, name: str):
    """The pool entry for one machine, or the reason it cannot be used."""
    from onecmd.hub import pool
    name = name[2:] if name.startswith("m-") else name
    m = next((m for m in pool.snapshot(reg) if m["name"] == name), None)
    if m is None:
        return f"no machine named {name!r} (see: 1cmd ls)"
    if not m["online"]:
        return f"{name} is offline"
    if not m["access"]:
        return f"commands are switched off for {name}"
    return m


def remote_command(command: str, gpu_idx: list[int]) -> str:
    return (f"export CUDA_VISIBLE_DEVICES={','.join(map(str, gpu_idx))}; " if gpu_idx else "") + command


def ssh_dest(m: dict) -> str:
    return f"{m['user']}@m-{m['name']}" if m["user"] else f"m-{m['name']}"


def _pool_cmd(argv: list[str]) -> int:
    import argparse
    import json
    import shlex
    from onecmd.hub import pool
    cmd, rest = argv[0], argv[1:]
    reg = _registry()
    if reg is None:
        sys.stderr.write("1cmd: no machines yet (this runs on the hub host)\n")
        return 1
    if cmd == "ls":
        as_json = "--json" in rest
        label = next((a for a in rest if not a.startswith("-")), "").lower()
        snap = [m for m in pool.snapshot(reg) if not label or label in m["labels"]]
        for m in snap:
            m.pop("id", None)
        print(json.dumps(snap, ensure_ascii=False, indent=1) if as_json else pool.table(snap))
        return 0
    usage = "usage: 1cmd run --on <machine> [--gpu 0,1] -- <command>\n"
    command: list[str] = []
    if "--" in rest:
        i = rest.index("--")
        rest, command = rest[:i], rest[i + 1:]
    ap = argparse.ArgumentParser(prog="1cmd run", add_help=False)
    ap.add_argument("--on", default="")
    ap.add_argument("--gpu", default="")
    try:
        a = ap.parse_args(rest)
    except SystemExit:
        sys.stderr.write(usage)
        return 2
    idx = parse_gpus(a.gpu) if a.gpu else []
    if not a.on or not command or idx is None:
        sys.stderr.write(usage)
        return 2
    m = find(reg, a.on)
    if isinstance(m, str):
        sys.stderr.write(f"1cmd: {m}\n")
        return 3
    text = command[0] if len(command) == 1 else shlex.join(command)
    os.execvp("ssh", ["ssh", ssh_dest(m), remote_command(text, idx)])
    return 0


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
    if argv and argv[0] in ("ls", "run"):
        return _pool_cmd(argv)
    if argv and argv[0] == "mcp":
        from onecmd.hub import mcp
        return mcp.serve()
    sys.stderr.write(__doc__.strip() + "\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
