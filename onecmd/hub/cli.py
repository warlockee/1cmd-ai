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
  1cmd exec <machine> [-t secs] -- <command>
                                  run it through the machine's agent instead of
                                  ssh: works even when ssh to it does not (as
                                  the agent's user, up to 600 s, output at the end)
  1cmd link <from> [user@]<to>    let machine <from> ssh to machine <to>: a key
                                  of its own, installed on <to>, and `ssh <to>`
                                  on <from>; each connection goes direct when
                                  <to> is reachable, otherwise through the hub
  1cmd unlink <from> <to>         take that back
  1cmd links                      list them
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
import subprocess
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


def remote_command(command: str, gpu_idx: list[int], shell: str = "sh", ssh: bool = False) -> str:
    """*command* with its GPUs chosen, in the machine's own shell.

    Over ssh a Windows machine gets it encoded, as one PowerShell invocation:
    its ssh server may hand the line to cmd.exe or to PowerShell, and this
    reads the same in both.  The exit code is that of the last command.
    """
    gpus = ",".join(map(str, gpu_idx))
    if shell not in ("powershell", "pwsh"):
        return (f"export CUDA_VISIBLE_DEVICES={gpus}; " if gpu_idx else "") + command
    text = (f"$env:CUDA_VISIBLE_DEVICES = '{gpus}'; " if gpu_idx else "") + command
    if not ssh:
        return text
    import base64
    script = ("$ProgressPreference = 'SilentlyContinue'\n" + text
              + "\nif (-not $?) { if ($LASTEXITCODE) { exit $LASTEXITCODE }; exit 1 }")
    return f"{shell} -NoProfile -NonInteractive -EncodedCommand " + base64.b64encode(script.encode("utf-16-le")).decode()


def ssh_dest(m: dict) -> str:
    return f"{m['user']}@m-{m['name']}" if m["user"] else f"m-{m['name']}"


def agent_exec(name: str, command: str, timeout: int = 120) -> dict:
    """Run *command* on a machine through its agent (no ssh).  exit is None on failure."""
    import json
    try:
        sock = socket.create_connection((PROXY_HOST, PROXY_PORT), timeout=20)
    except OSError as e:
        return {"exit": None, "output": "", "error": f"cannot reach the hub at {PROXY_HOST}:{PROXY_PORT}: {e}"}
    try:
        sock.sendall(f"!run {name} {int(timeout)}\n".encode() + command.encode())
        sock.shutdown(socket.SHUT_WR)
        sock.settimeout(timeout + 60)
        data = b""
        while not data.endswith(b"\n"):
            chunk = sock.recv(65536)
            if not chunk:
                break
            data += chunk
    except OSError as e:
        return {"exit": None, "output": "", "error": str(e)}
    finally:
        sock.close()
    try:
        return json.loads(data.decode("utf-8", "replace"))
    except ValueError:
        return {"exit": None, "output": "", "error": "this hub is too old for 1cmd exec (restart it after upgrading)"}


# ssh's own failures (the remote command never ran), as opposed to a command exiting 255.
SSH_FAILED = ("Permission denied", "Connection closed by", "Connection refused", "kex_exchange_identification",
              "Host key verification failed", "Could not resolve", "onecmd: ", "ssh: ", "Connection timed out",
              "UNPROTECTED PRIVATE KEY", "Too many authentication failures")


def ssh_failed(code: int, stderr: str) -> bool:
    return code == 255 and any(s in stderr for s in SSH_FAILED)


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
    import subprocess
    import threading
    proc = subprocess.Popen(["ssh", "-o", "BatchMode=yes", ssh_dest(m), remote_command(text, idx, m["shell"], ssh=True)],
                            stderr=subprocess.PIPE)
    tail = []

    def relay():                                   # pass stderr through, keep its tail
        for line in iter(proc.stderr.readline, b""):
            sys.stderr.buffer.write(line)
            sys.stderr.flush()
            tail.append(line.decode("utf-8", "replace"))
            del tail[:-40]
    t = threading.Thread(target=relay, daemon=True)
    t.start()
    code = proc.wait()
    t.join(2)
    if not ssh_failed(code, "".join(tail)):
        return code
    sys.stderr.write(f"1cmd: ssh to {m['name']} failed; running it through the agent instead "
                     f"(1cmd exec). Output comes at the end; limit 600 s.\n")
    r = agent_exec(m["name"], remote_command(text, idx, m["shell"]), 600)
    sys.stdout.write(r.get("output") or "")
    if r.get("exit") is None:
        sys.stderr.write(f"1cmd: {r.get('error') or 'no result'}\n")
        return 1
    return int(r["exit"])


def _exec_cmd(argv: list[str]) -> int:
    usage = "usage: 1cmd exec <machine> [-t seconds] -- <command>\n"
    import shlex
    command: list[str] = []
    if "--" in argv:
        i = argv.index("--")
        argv, command = argv[:i], argv[i + 1:]
    timeout, args = 120, []
    it = iter(argv)
    for a in it:
        if a == "-t":
            try:
                timeout = max(1, min(600, int(next(it))))
            except (StopIteration, ValueError):
                sys.stderr.write(usage)
                return 2
        else:
            args.append(a)
    if len(args) == 2 and not command:            # 1cmd exec <machine> '<command>'
        args, command = args[:1], args[1:]
    if len(args) != 1 or not command:
        sys.stderr.write(usage)
        return 2
    text = command[0] if len(command) == 1 else shlex.join(command)
    r = agent_exec(args[0][2:] if args[0].startswith("m-") else args[0], text, timeout)
    sys.stdout.write(r.get("output") or "")
    if r.get("exit") is None:
        sys.stderr.write(f"1cmd: {r.get('error') or 'no result'}\n")
        return 1
    return int(r["exit"])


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
        code = subprocess.call(["ssh", dest, *rest])
        if code == 255:                 # say what else works, where it is needed
            sys.stderr.write(f"1cmd: if that was ssh itself failing: `1cmd exec {name} -- <command>` runs through the "
                             f"machine's agent with no ssh, also to look at and repair ssh there.\n")
        return code
    if argv and argv[0] in ("ls", "run"):
        return _pool_cmd(argv)
    if argv and argv[0] == "exec":
        return _exec_cmd(argv[1:])
    if argv and argv[0] in ("link", "unlink", "links"):
        from onecmd.hub import peerlink
        return peerlink.main(argv)
    if argv and argv[0] == "mcp":
        from onecmd.hub import mcp
        return mcp.serve()
    sys.stderr.write(__doc__.strip() + "\n")
    return 2


if __name__ == "__main__":
    sys.exit(main())
