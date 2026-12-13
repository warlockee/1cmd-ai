"""`1cmd link <from> <to>`: let one machine ssh to another, set up end to end.

Everything goes through the machines' agents (no ssh from the hub needed):

1. <from> gets a key of its own, ~/.ssh/id_1cmd_peer (made once).
2. Its public half is added to authorized_keys of <to>'s agent user.
3. <from> tries <to>'s own addresses; the first one it can ssh to is used
   directly (same LAN, VPN, Tailscale...).
4. Otherwise the hub relays: `ProxyCommand python3 ~/.1cmd/agent.py connect <to>`,
   which the hub only honours for links made here.
5. `ssh <to>` (and scp/rsync) then works on <from>, from a block in its
   ~/.ssh/config that this command owns and replaces.

The owner's own keys and config lines are never touched.
"""
from __future__ import annotations

import json
import shlex
import sys

HOME = 'h=${HOME:-$(eval echo ~"$(id -un)")}; umask 077; mkdir -p "$h/.ssh"'

# Runs on <from>: try the addresses, else the relay; write the ssh config block; test it.
CONFIGURE = r'''
import json, os, pwd, subprocess, sys
a = json.loads(sys.argv[1])
h = os.environ.get("HOME") or pwd.getpwuid(os.getuid()).pw_dir
key = os.path.join(h, ".ssh", "id_1cmd_peer")
kh = os.path.join(h, ".ssh", "known_hosts_1cmd")
agent = os.path.join(h, ".1cmd", "agent.py")
dst, user = a["dst"], a["user"]
base = ["-i", key, "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "ConnectTimeout=4",
        "-o", "StrictHostKeyChecking=accept-new", "-o", "UserKnownHostsFile=" + kh,
        "-o", "HostKeyAlias=1cmd-" + dst]
def works(extra, host):
    try:
        return subprocess.run(["ssh"] + base + extra + [user + "@" + host, "true"], stdin=subprocess.DEVNULL,
                              stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=40).returncode == 0
    except Exception:
        return False
how, host, proxy = None, None, None
for addr in a["addrs"]:
    if works([], addr):
        how, host = "direct", addr
        break
if how is None:
    try:
        relay_ok = "def cmd_connect" in open(agent).read()
    except OSError:
        relay_ok = False
    if not relay_ok:
        print(json.dumps({"ok": False, "why": "the agent here is older than 0.9; it updates itself within a minute, then try again"}))
        sys.exit(0)
    proxy = "%s %s connect %s" % (sys.executable, agent, dst)
    if works(["-o", "ProxyCommand=" + proxy], dst):
        how, host = "relay", dst
if how is None:
    print(json.dumps({"ok": False, "why": "cannot log in to %s as %s, neither directly (%s) nor through the hub"
                      % (dst, user, ", ".join(a["addrs"]) or "no address found")}))
    sys.exit(0)
begin, end = "# 1cmd link: %s (begin)" % dst, "# 1cmd link: %s (end)" % dst
block = [begin, "Host %s m-%s" % (dst, dst), "    HostName %s" % host, "    User %s" % user,
         "    IdentityFile %s" % key, "    IdentitiesOnly yes", "    HostKeyAlias 1cmd-%s" % dst,
         "    UserKnownHostsFile %s" % kh, "    StrictHostKeyChecking accept-new"]
if proxy:
    block.append("    ProxyCommand %s" % proxy)
block.append(end)
cfg = os.path.join(h, ".ssh", "config")
try:
    lines = open(cfg).read().splitlines()
except OSError:
    lines = []
out, skip = [], False
for line in lines:
    if line.strip() == begin:
        skip = True
    elif skip and line.strip() == end:
        skip = False
    elif not skip:
        out.append(line)
text = "\n".join(block + [""] + out).rstrip("\n") + "\n"   # first, so it wins over Host * lines
with open(cfg, "w") as f:
    f.write(text)
os.chmod(cfg, 0o600)
ok = subprocess.run(["ssh", "-o", "BatchMode=yes", dst, "true"], stdin=subprocess.DEVNULL,
                    stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=60).returncode == 0
print(json.dumps({"ok": ok, "how": how, "host": host, "why": "" if ok else "the config was written but `ssh %s` still fails" % dst}))
'''

UNCONFIGURE = r'''
import os, pwd, sys
dst = sys.argv[1]
cfg = os.path.join(os.environ.get("HOME") or pwd.getpwuid(os.getuid()).pw_dir, ".ssh", "config")
begin, end = "# 1cmd link: %s (begin)" % dst, "# 1cmd link: %s (end)" % dst
try:
    lines = open(cfg).read().splitlines()
except OSError:
    sys.exit(0)
out, skip = [], False
for line in lines:
    if line.strip() == begin:
        skip = True
    elif skip and line.strip() == end:
        skip = False
    elif not skip:
        out.append(line)
open(cfg, "w").write("\n".join(out).lstrip("\n") + ("\n" if out else ""))
print("ok")
'''


def _py(script: str, *args: str) -> str:
    """A shell command running *script* with python3 on the machine."""
    return "python3 -c " + shlex.quote(script) + "".join(" " + shlex.quote(a) for a in args)


def _say(msg: str) -> None:
    sys.stderr.write(f"1cmd: {msg}\n")


def link(src: dict, dst: dict, reg, run) -> int:
    print(f"Linking {src['name']} -> {dst['name']} ...")
    r = run(src["name"], f'{HOME}; k="$h/.ssh/id_1cmd_peer"; '
            f'[ -f "$k" ] || ssh-keygen -q -t ed25519 -N "" -C "1cmd-peer-{src["name"]}" -f "$k" </dev/null; '
            'cat "$k.pub"', 60)
    pub = (r.get("output") or "").strip().splitlines()[-1:] or [""]
    pub = pub[0]
    if r.get("exit") != 0 or not pub.startswith("ssh-"):
        _say(f"could not make a key on {src['name']}: {r.get('error') or r.get('output') or 'no output'}")
        return 1
    q = shlex.quote(pub)
    if dst["login"] != dst["user"]:             # another account on <to>: its home, its ownership
        u = shlex.quote(dst["login"])
        home = (f'h=$(eval echo ~{u}); [ -d "$h" ] || {{ echo "no user {dst["login"]} there"; exit 1; }}; '
                f'umask 077; mkdir -p "$h/.ssh"; trap \'chown -R {u} "$h/.ssh"\' EXIT')
    else:
        home = HOME
    r = run(dst["name"], f'{home}; f="$h/.ssh/authorized_keys"; touch "$f"; '
            f'grep -qxF {q} "$f" || echo {q} >> "$f"; '
            'a=$(hostname -I 2>/dev/null) || a=$(ifconfig 2>/dev/null | awk \'/inet /{print $2}\'); '
            'echo "ADDRS $a"', 60)
    if r.get("exit") != 0:
        _say(f"could not authorize the key on {dst['name']}: {r.get('error') or r.get('output')}")
        return 1
    line = next((l for l in (r.get("output") or "").splitlines() if l.startswith("ADDRS")), "ADDRS")
    addrs = [a for a in line.split()[1:] if ":" not in a and not a.startswith(("127.", "169.254.", "172.17."))][:6]
    reg.add_peer_link(src["id"], dst["id"])
    args = json.dumps({"dst": dst["name"], "user": dst["login"], "addrs": addrs})
    r = run(src["name"], _py(CONFIGURE, args), 300)
    try:
        res = json.loads((r.get("output") or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        _say(f"setting up ssh on {src['name']} failed: {r.get('error') or r.get('output') or 'no output'}")
        return 1
    if not res.get("ok"):
        _say(res.get("why") or "failed")
        return 1
    via = (f"directly, at {res['host']}" if res["how"] == "direct"
           else "through the hub (no direct route between them; slower for large transfers)")
    print(f"Done. On {src['name']}: `ssh {dst['name']}` logs in to {dst['name']} as {dst['login']}, {via}.\n"
          f"scp and rsync work the same way (e.g. rsync -a out/ {dst['name']}:out/).")
    return 0


def unlink(src: dict, dst: dict, reg, run) -> int:
    reg.remove_peer_link(src["id"], dst["id"])
    run(src["name"], _py(UNCONFIGURE, dst["name"]), 60)
    r = run(src["name"], 'h=${HOME:-$(eval echo ~"$(id -un)")}; cat "$h/.ssh/id_1cmd_peer.pub" 2>/dev/null', 30)
    pub = (r.get("output") or "").strip()
    if pub.startswith("ssh-"):
        q = shlex.quote(pub)
        run(dst["name"], 'h=${HOME:-$(eval echo ~"$(id -un)")}; f="$h/.ssh/authorized_keys"; '
            f'[ -f "$f" ] && grep -vxF {q} "$f" > "$f.1cmd" ; [ -f "$f.1cmd" ] && cat "$f.1cmd" > "$f" && rm -f "$f.1cmd"', 30)
    print(f"Unlinked: {src['name']} can no longer reach {dst['name']} through 1cmd.")
    return 0


def main(argv: list[str]) -> int:
    from onecmd.hub import pool
    from onecmd.hub.cli import _registry, agent_exec
    reg = _registry()
    if reg is None:
        _say("no machines yet (this runs on the hub host)")
        return 1
    if argv[0] == "links":
        links = reg.peer_links()
        print("\n".join(f"{a} -> {b}" for a, b in links) if links else "No links. Make one: 1cmd link <from> <to>")
        return 0
    if len(argv) != 3:
        _say(f"usage: 1cmd {argv[0]} <from> <to>")
        return 2
    snap = {m["name"]: m for m in pool.snapshot(reg)}
    ends = []
    for i, name in enumerate(argv[1:]):
        login, _, name = name.rpartition("@")
        name = name[2:] if name.startswith("m-") else name
        m = dict(snap[name]) if name in snap else None
        if m is None:
            _say(f"no machine named {name!r} (see: 1cmd ls)")
            return 1
        if argv[0] == "link" and not (m["online"] and m["access"]):
            _say(f"{name} is {'offline' if not m['online'] else 'not accepting commands'}")
            return 1
        m["login"] = (login if i == 1 and login else m["user"]) or "root"
        if m["login"] != m["user"] and m["user"] not in ("root", ""):
            _say(f"only root can set up another account; the agent on {name} runs as {m['user']}")
            return 1
        ends.append(m)
    if ends[0]["name"] == ends[1]["name"]:
        _say("from and to are the same machine")
        return 2
    return (link if argv[0] == "link" else unlink)(ends[0], ends[1], reg, agent_exec)
