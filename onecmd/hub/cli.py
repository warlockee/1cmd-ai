"""`1cmd` on the hub host: ssh to machines through the hub's local proxy.

  1cmd connect <machine> [port]   raw bridge on stdio (ssh ProxyCommand)
  1cmd ssh [user@]<machine> [ssh args]
                                  ssh to a machine; the user defaults to the
                                  one its agent runs as
  1cmd ls [label] [--json]        the pool right now: free GPUs and their memory,
                                  CPU, free memory and disk, labels
  1cmd pick [filters] [--json]    name a machine (and GPUs) that fits
  1cmd run [filters] -- <command> pick one, then run the command there with
                                  CUDA_VISIBLE_DEVICES set to the GPUs picked
  1cmd mcp                        the same pool as MCP tools on stdio, for any agent

filters: --gpus N  --vram GB (free, per GPU)  --model h100  --mem GB  --disk GB
         --label L  --on <machine>
Usage is as of each machine's last check-in (every 30 s). A pick holds its GPUs
for two minutes so jobs started close together land on different ones.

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


def _filters(argv: list[str]):
    import argparse
    ap = argparse.ArgumentParser(prog="1cmd", add_help=False)
    ap.add_argument("--gpus", type=int, default=0)
    ap.add_argument("--vram", type=float, default=0)
    ap.add_argument("--mem", type=float, default=0)
    ap.add_argument("--disk", type=float, default=0)
    ap.add_argument("--label", default="")
    ap.add_argument("--model", default="")
    ap.add_argument("--on", default="")
    ap.add_argument("--json", action="store_true")
    return ap.parse_args(argv)


def choose(reg, *, gpus=0, vram=0, mem=0, disk=0, label="", model="", on="", hold=True):
    """Pick from the pool and hold the GPUs.  Returns (machine, gpu indices) or a reason."""
    from onecmd.hub import pool
    got = pool.pick(pool.snapshot(reg), gpus=gpus, vram_gb=vram, mem_gb=mem, disk_gb=disk,
                    label=label, model=model, name=on[2:] if on.startswith("m-") else on)
    if not isinstance(got, str) and hold and got[1]:
        reg.claim_gpus(got[0]["id"], got[1])
    return got


def remote_command(command: str, gpu_idx: list[int]) -> str:
    return (f"export CUDA_VISIBLE_DEVICES={','.join(map(str, gpu_idx))}; " if gpu_idx else "") + command


def ssh_dest(m: dict) -> str:
    return f"{m['user']}@m-{m['name']}" if m["user"] else f"m-{m['name']}"


def _pool_cmd(argv: list[str]) -> int:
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
    command: list[str] = []
    if "--" in rest:
        i = rest.index("--")
        rest, command = rest[:i], rest[i + 1:]
    try:
        a = _filters(rest)
    except SystemExit:
        return 2
    if cmd == "run" and not command:
        sys.stderr.write("usage: 1cmd run [filters] -- <command>\n")
        return 2
    got = choose(reg, gpus=a.gpus, vram=a.vram, mem=a.mem, disk=a.disk, label=a.label, model=a.model, on=a.on)
    if isinstance(got, str):
        sys.stderr.write(f"1cmd: {got}\n")
        return 3
    m, idx = got
    if cmd == "pick":
        print(json.dumps({"machine": m["name"], "gpus": idx, "ssh": f"1cmd ssh {m['name']}"}) if a.json
              else m["name"] + (" " + ",".join(map(str, idx)) if idx else ""))
        return 0
    sys.stderr.write(f"1cmd: running on {m['name']}" + (f", GPU {','.join(map(str, idx))}" if idx else "") + "\n")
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
    if argv and argv[0] in ("ls", "pick", "run"):
        return _pool_cmd(argv)
    if argv and argv[0] == "mcp":
        from onecmd.hub import mcp
        return mcp.serve()
    sys.stderr.write(__doc__.strip() + "\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
