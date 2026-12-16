"""`1cmd link <from> <to>`: let one machine ssh to another, set up end to end.

Everything goes through the machines' agents (no ssh from the hub needed):

1. <from> gets a key of its own, ~/.ssh/id_1cmd_peer (made once).
2. Its public half is added to authorized_keys of the account on <to>, and
   <to>'s ssh host keys are read there and pinned on <from>, so <from> never
   has to trust whatever answers first.
3. `ssh <to>` (and scp/rsync) then works on <from>, from a block in its
   ~/.ssh/config that this command owns and replaces.  Each connection picks
   its own route: straight to one of <to>'s addresses when it answers with the
   pinned host key (same LAN, VPN, public address), otherwise relayed by the
   hub, which only honours links made here.  A laptop that changes networks
   keeps working without linking again.

The owner's own keys and config lines are never touched.
"""
from __future__ import annotations

import ipaddress
import json
import shlex
import sys

HOME = 'h=${HOME:-$(eval echo ~"$(id -un)")}; umask 077; mkdir -p "$h/.ssh"'

# Runs on <from>: pin the host keys, write the ssh config block, test it.
CONFIGURE = r'''
import json, os, subprocess, sys
a = json.loads(sys.argv[1])
h = os.environ.get("HOME") or os.path.expanduser("~")
os.makedirs(os.path.join(h, ".ssh"), exist_ok=True)
win = os.name == "nt"
def path(*parts):                       # ssh on Windows reads / as well, and \\ would need escaping
    p = os.path.join(h, *parts)
    return p.replace("\\", "/") if win else p
def word(p):                            # a path with a space in it, in the ssh config
    return '"%s"' % p if " " in p else p
key, kh, agent = path(".ssh", "id_1cmd_peer"), path(".ssh", "known_hosts_1cmd"), path(".1cmd", "agent.py")
dst, user, alias = a["dst"], a["user"], "1cmd-" + a["dst"]
def done(**kw):
    print(json.dumps(kw))
    sys.exit(0)
try:
    ready = "def _direct_route" in open(agent).read()
except OSError:
    ready = False
if not ready:
    done(ok=False, why="the agent here is older than 0.10; it updates itself within a minute, then try again")
try:
    known = [l for l in open(kh).read().splitlines() if l.split()[:1] != [alias]]
except OSError:
    known = []
with open(kh, "w") as f:
    f.write("\n".join(known + [alias + " " + k for k in a["hostkeys"]]) + "\n")
os.chmod(kh, 0o600)
try:
    os.remove(os.path.join(h, ".1cmd", "routes.json"))
except OSError:
    pass
python = sys.executable.replace("\\", "/") if win else sys.executable
proxy = [python, agent, "connect", dst, "22"] + (["--try", ",".join(a["addrs"])] if a["addrs"] else [])
begin, end = "# 1cmd link: %s (begin)" % dst, "# 1cmd link: %s (end)" % dst
block = [begin, "Host %s m-%s" % (dst, dst), "    HostName %s" % dst, "    User %s" % user,
         "    IdentityFile %s" % word(key), "    IdentitiesOnly yes", "    HostKeyAlias %s" % alias,
         "    UserKnownHostsFile %s" % word(kh),
         "    StrictHostKeyChecking %s" % ("yes" if a["hostkeys"] else "accept-new"),
         "    ProxyCommand %s" % " ".join(word(x) for x in proxy), end]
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
try:
    t = subprocess.run(["ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=30", dst, "true"],
                       stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=90)
    ok, err = t.returncode == 0, (t.stderr.decode("utf-8", "replace").strip().splitlines() or [""])[-1]
except Exception as e:
    ok, err = False, str(e)
try:
    how = subprocess.run(proxy + ["--probe"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                         timeout=60).stdout.decode().split()
except Exception:
    how = []
done(ok=ok, how=(how or ["relay"])[0], host=(how + ["", ""])[1],
     why="" if ok else "the config was written but `ssh %s` fails: %s" % (dst, err or "no message"))
'''

UNCONFIGURE = r'''
import os, sys
dst = sys.argv[1]
cfg = os.path.join(os.environ.get("HOME") or os.path.expanduser("~"), ".ssh", "config")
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


# Runs on a Windows <from>: its key (made here, so that the empty passphrase is
# passed the same way by every PowerShell).
WIN_KEY = r'''
import os, subprocess, sys
d = os.path.join(os.path.expanduser("~"), ".ssh")
os.makedirs(d, exist_ok=True)
k = os.path.join(d, "id_1cmd_peer")
if not os.path.exists(k):
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", sys.argv[1], "-f", k],
                   stdin=subprocess.DEVNULL, check=True)
print(open(k + ".pub").read().strip())
'''

# Runs on a Windows <to>: where Windows' ssh server reads this user's keys.
_WIN_KEYFILE = r"""$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
$member = [bool](whoami /groups /fo csv /nh | Select-String -SimpleMatch 'S-1-5-32-544')
$ssh = Join-Path $env:ProgramData 'ssh'
$f = if ($member) { Join-Path $ssh 'administrators_authorized_keys' } else { Join-Path $env:USERPROFILE '.ssh\authorized_keys' }
if ($member -and -not $admin) { 'the agent there has no administrator rights, and Windows keeps the keys of administrators in a file that needs them'; exit 1 }
"""
WIN_AUTHORIZE = _WIN_KEYFILE + r"""if (-not (Get-Service sshd -ErrorAction SilentlyContinue | Where-Object { $_.Status -eq 'Running' })) { 'no ssh server runs there yet (on the hub: .exec <machine> on sets it up)'; exit 1 }
New-Item -ItemType Directory -Force -Path (Split-Path $f) | Out-Null
if (-not ((Test-Path $f) -and (Select-String -Path $f -SimpleMatch '__KEY__' -Quiet))) { Add-Content -Path $f -Encoding ascii -Value '__KEY__' }
if ($member) { icacls.exe $f /inheritance:r /grant '*S-1-5-32-544:F' /grant '*S-1-5-18:F' | Out-Null }
'ADDRS ' + (([Net.Dns]::GetHostAddresses($env:COMPUTERNAME) | Where-Object { $_.AddressFamily -eq 'InterNetwork' } | ForEach-Object { $_.IPAddressToString }) -join ' ')
Get-ChildItem (Join-Path $ssh 'ssh_host_*_key.pub') -ErrorAction SilentlyContinue | ForEach-Object { $p = (Get-Content $_.FullName -TotalCount 1).Split(' '); "HOSTKEY $($p[0]) $($p[1])" }
exit 0
"""
WIN_REVOKE = _WIN_KEYFILE + r"""if (Test-Path $f) { $keep = @(Get-Content $f | Where-Object { $_ -ne '__KEY__' }); Set-Content -Path $f -Encoding ascii -Value $keep }
exit 0
"""


def _win(m: dict) -> bool:
    return m.get("shell") in ("powershell", "pwsh")


def _py(script: str, *args: str, win: bool = False) -> str:
    """A shell command running *script* with python on the machine (the agent's own on Windows)."""
    if not win:
        return "python3 -c " + shlex.quote(script) + "".join(" " + shlex.quote(a) for a in args)
    import base64
    b64 = lambda text: base64.b64encode(text.encode()).decode()      # nothing for PowerShell to requote
    loader = ("import base64,sys;sys.argv=['-c']+[base64.b64decode(a).decode() for a in sys.argv[1:]];"
              f"exec(base64.b64decode('{b64(script)}').decode())")
    return ('& (Join-Path $env:USERPROFILE \'.1cmd\\python\\python.exe\') -c "' + loader + '"'
            + "".join(" " + b64(a) for a in args))


def _say(msg: str) -> None:
    sys.stderr.write(f"1cmd: {msg}\n")


def _public(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr)
    except ValueError:
        return False
    return ip.version == 4 and ip.is_global


def link(src: dict, dst: dict, reg, run) -> tuple[bool, str]:
    if _win(src):
        r = run(src["name"], _py(WIN_KEY, f"1cmd-peer-{src['name']}", win=True), 60)
    else:
        r = run(src["name"], f'{HOME}; k="$h/.ssh/id_1cmd_peer"; '
                f'[ -f "$k" ] || ssh-keygen -q -t ed25519 -N "" -C "1cmd-peer-{src["name"]}" -f "$k" </dev/null; '
                'cat "$k.pub"', 60)
    pub = ((r.get("output") or "").strip().splitlines()[-1:] or [""])[0]
    if r.get("exit") != 0 or not pub.startswith("ssh-"):
        return False, f"could not make a key on {src['name']}: {r.get('error') or r.get('output') or 'no output'}"
    q = shlex.quote(pub)
    if dst["login"] != dst["user"]:             # another account on <to>: its home, its ownership
        u = shlex.quote(dst["login"])
        sudo = "" if dst["root"] == "root" else "sudo -n "
        inner = (f'h=$(eval echo ~{u}); [ -d "$h" ] || {{ echo "no user {dst["login"]} there"; exit 1; }}; '
                 f'umask 077; mkdir -p "$h/.ssh"; f="$h/.ssh/authorized_keys"; touch "$f"; '
                 f'grep -qxF {q} "$f" || echo {q} >> "$f"; chown -R {u} "$h/.ssh"')
        install = f"{sudo}sh -c {shlex.quote(inner)}"
    else:
        install = f'{HOME}; f="$h/.ssh/authorized_keys"; touch "$f"; grep -qxF {q} "$f" || echo {q} >> "$f"'
    if _win(dst):
        r = run(dst["name"], WIN_AUTHORIZE.replace("__KEY__", pub.replace("'", "''")), 60)
    else:
        r = run(dst["name"], f'{install} || exit 1; '
                'a=$(hostname -I 2>/dev/null) || a=$(ifconfig 2>/dev/null | awk \'/inet /{print $2}\'); '
                'echo "ADDRS" $a; for k in /etc/ssh/ssh_host_*_key.pub; do '
                '[ -r "$k" ] && echo "HOSTKEY $(cut -d" " -f1,2 "$k")"; done; true', 60)
    if r.get("exit") != 0:
        return False, f"could not authorize the key on {dst['name']}: {r.get('error') or r.get('output')}"
    lines = (r.get("output") or "").splitlines()
    line = next((l for l in lines if l.startswith("ADDRS")), "ADDRS")
    addrs = [a for a in line.split()[1:] if ":" not in a and not a.startswith(("127.", "169.254.", "172.17."))][:5]
    # The address the hub sees <to> at, unless both sit behind it (then it is their router).
    if _public(dst.get("origin", "")) and dst["origin"] != src.get("origin") and dst["origin"] not in addrs:
        addrs.append(dst["origin"])
    hostkeys = [l[8:].strip() for l in lines if l.startswith("HOSTKEY ") and len(l.split()) == 3]
    reg.add_peer_link(src["id"], dst["id"])
    args = json.dumps({"dst": dst["name"], "user": dst["login"], "addrs": addrs, "hostkeys": hostkeys})
    r = run(src["name"], _py(CONFIGURE, args, win=_win(src)), 300)
    try:
        res = json.loads((r.get("output") or "").strip().splitlines()[-1])
    except (ValueError, IndexError):
        return False, f"setting up ssh on {src['name']} failed: {r.get('error') or r.get('output') or 'no output'}"
    if not res.get("ok"):
        return False, res.get("why") or "failed"
    via = (f"directly, at {res['host']}" if res.get("how") == "direct"
           else "through the hub for now (no direct route between them; it switches by itself when one appears)")
    also = ("scp works the same way (Windows has no rsync)." if _win(src) or _win(dst) else
            f"scp and rsync work the same way (e.g. rsync -a out/ {dst['name']}:out/).")
    return True, f"Linked. On {src['name']}: `ssh {dst['name']}` logs in to {dst['name']} as {dst['login']}, {via}.\n{also}"


def unlink(src: dict, dst: dict, reg, run) -> tuple[bool, str]:
    reg.remove_peer_link(src["id"], dst["id"])
    run(src["name"], _py(UNCONFIGURE, dst["name"], win=_win(src)), 60)
    r = run(src["name"], "Get-Content (Join-Path $env:USERPROFILE '.ssh\\id_1cmd_peer.pub') -ErrorAction SilentlyContinue"
            if _win(src) else 'h=${HOME:-$(eval echo ~"$(id -un)")}; cat "$h/.ssh/id_1cmd_peer.pub" 2>/dev/null', 30)
    pub = (r.get("output") or "").strip()
    if pub.startswith("ssh-") and _win(dst):
        run(dst["name"], WIN_REVOKE.replace("__KEY__", pub.replace("'", "''")), 30)
    elif pub.startswith("ssh-"):
        q = shlex.quote(pub)
        clean = ('f="$h/.ssh/authorized_keys"; [ -f "$f" ] || exit 0; '
                 f'grep -vxF {q} "$f" > "$f.1cmd"; cat "$f.1cmd" > "$f"; rm -f "$f.1cmd"')
        run(dst["name"], 'h=${HOME:-$(eval echo ~"$(id -un)")}; ' + clean, 30)
        if dst["root"]:                         # the key may sit in another account there
            sudo = "" if dst["root"] == "root" else "sudo -n "
            scan = ('for h in /root /home/* /Users/*; do f="$h/.ssh/authorized_keys"; '
                    f'[ -f "$f" ] && grep -qxF {q} "$f" && {{ grep -vxF {q} "$f" > "$f.1cmd"; cat "$f.1cmd" > "$f"; rm -f "$f.1cmd"; }}; '
                    'done; true')
            run(dst["name"], f"{sudo}sh -c {shlex.quote(scan)}", 30)
    return True, f"Unlinked: {src['name']} can no longer reach {dst['name']} through 1cmd."


def do(reg, action: str, a: str, b: str, run) -> tuple[bool, str]:
    """link or unlink machine *a* -> *b* (*b* may be user@machine)."""
    from onecmd.hub import pool
    origins = {m.name: m.origin for m in reg.list()}
    snap = {m["name"]: m for m in pool.snapshot(reg)}
    ends = []
    for i, name in enumerate((a, b)):
        login, _, name = name.rpartition("@")
        name = name[2:] if name.startswith("m-") else name
        m = dict(snap[name]) if name in snap else None
        if m is None:
            return False, f"no machine named {name!r}"
        if action == "link" and not (m["online"] and m["access"]):
            return False, f"{name} is {'offline' if not m['online'] else 'not accepting commands'}"
        if action == "link" and login and i == 1 and login != m["user"] and _win(m):
            return False, f"{name} is a Windows machine: link reaches the agent's own account there ({m['user']}) only"
        m["origin"] = origins.get(name, "")
        m["login"] = (login if i == 1 and login else m["user"]) or "root"
        if action == "link" and m["login"] != m["user"] and not m["root"]:
            return False, (f"setting up another account needs root, and the agent on {name} runs as "
                           f"{m['user']} without it. Once, on {name}: python3 ~/.1cmd/agent.py root on")
        ends.append(m)
    if ends[0]["name"] == ends[1]["name"]:
        return False, "from and to are the same machine"
    return (link if action == "link" else unlink)(ends[0], ends[1], reg, run)


def main(argv: list[str]) -> int:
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
        _say(f"usage: 1cmd {argv[0]} <from> [user@]<to>")
        return 2
    if argv[0] == "link":
        print(f"Linking {argv[1]} -> {argv[2]} ...", flush=True)
    ok, msg = do(reg, argv[0], argv[1], argv[2], agent_exec)
    if ok:
        print(msg)
    else:
        _say(msg)
    return 0 if ok else 1
