"""The hub's own SSH key for reaching fleet machines, and its ssh config.

Created on first start; the public half is installed on each machine through
the command channel when the machine joins (or when commands are turned back
on for it), so `1cmd ssh <machine>` works with no manual step.
"""
from __future__ import annotations

import logging
import os
import shlex
import shutil
import subprocess
import sys
from pathlib import Path

log = logging.getLogger(__name__)

KEY_COMMENT = "1cmd-hub-to-fleet"
CONFIG_MARK = "# 1cmd: ssh m-<machine>"


def ensure_key(home: Path | None = None) -> str | None:
    """Create ~/.ssh/id_1cmd_fleet if missing; return its public key line."""
    ssh = (home or Path.home()) / ".ssh"
    key = ssh / "id_1cmd_fleet"
    if not key.exists():
        if not shutil.which("ssh-keygen"):
            log.warning("ssh-keygen not found: machines will not get the hub's ssh key")
            return None
        ssh.mkdir(mode=0o700, exist_ok=True)
        r = subprocess.run(["ssh-keygen", "-t", "ed25519", "-f", str(key), "-N", "", "-C", KEY_COMMENT, "-q"],
                           capture_output=True, text=True)
        if r.returncode != 0:
            log.warning("ssh-keygen failed: %s", r.stderr.strip())
            return None
    try:
        return (ssh / "id_1cmd_fleet.pub").read_text().strip()
    except OSError:
        return None


def ensure_ssh_config(home: Path | None = None, cli: str | None = None) -> None:
    ssh = (home or Path.home()) / ".ssh"
    cfg = ssh / "config"
    cli = cli or str(Path(sys.executable).parent / "1cmd")
    try:
        text = cfg.read_text() if cfg.exists() else ""
    except OSError:
        return
    if "1cmd connect" in text:
        return
    ssh.mkdir(mode=0o700, exist_ok=True)
    block = (f"\n{CONFIG_MARK} reaches a fleet machine through the hub.\n"
             "Host m-*\n"
             f"    ProxyCommand {cli} connect %n\n"
             "    IdentityFile ~/.ssh/id_1cmd_fleet\n"
             "    IdentitiesOnly yes\n"
             "    StrictHostKeyChecking accept-new\n"
             "    UserKnownHostsFile ~/.ssh/known_hosts_1cmd\n")
    with open(cfg, "a") as f:
        f.write(block)
    os.chmod(cfg, 0o600)


def install_command(pubkey: str) -> str:
    """Idempotent shell command that authorizes *pubkey* for the agent's user.

    The home directory comes from the user database, not $HOME: an agent
    running as a system service may have no HOME, and then ~ stays a literal
    "~" (a directory of that name used to be created instead of ~/.ssh).
    """
    q = shlex.quote(pubkey)
    return ('umask 077; h=${HOME:-$(eval echo ~"$(id -un)")}; f="$h/.ssh/authorized_keys"; '
            'mkdir -p "$h/.ssh" && touch "$f" && '
            f'(grep -qF {shlex.quote(KEY_COMMENT)} "$f" || echo {q} >> "$f") && echo "ok $f"; rc=$?; '
            # The machine's own ssh host keys, for the hub to pin (see pin_host_keys).
            'for k in /etc/ssh/ssh_host_*_key.pub; do [ -r "$k" ] && echo "HOSTKEY $(cut -d" " -f1,2 "$k")"; done; '
            'exit $rc')


def pin_host_keys(name: str, output: str, home: Path | None = None) -> int:
    """Make the hub's known hosts say what the machine itself says its host keys are.

    They come through the agent, which the owner enrolled, so nothing has to
    be trusted on first use, and a machine that was reinstalled and joined
    again (new host keys, same name) is not refused as an impostor.  Returns
    how many keys were pinned; with none reported, the file is left alone.
    """
    keys = [l[8:].strip() for l in output.splitlines() if l.startswith("HOSTKEY ") and len(l.split()) == 3]
    if not keys:
        return 0
    ssh = (home or Path.home()) / ".ssh"
    path = ssh / "known_hosts_1cmd"
    host = f"m-{name}"
    try:
        ssh.mkdir(mode=0o700, exist_ok=True)
        if path.exists():                  # also removes hashed entries, which cannot be matched by eye
            subprocess.run(["ssh-keygen", "-R", host, "-f", str(path)], capture_output=True, timeout=20)
            Path(str(path) + ".old").unlink(missing_ok=True)
        with open(path, "a") as f:
            f.write("".join(f"{host} {k}\n" for k in keys))
        os.chmod(path, 0o600)
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("could not pin the host keys of %s: %s", name, exc)
        return 0
    return len(keys)


def unpin_host_keys(name: str, home: Path | None = None) -> None:
    path = (home or Path.home()) / ".ssh" / "known_hosts_1cmd"
    try:
        if path.exists():
            subprocess.run(["ssh-keygen", "-R", f"m-{name}", "-f", str(path)], capture_output=True, timeout=20)
            Path(str(path) + ".old").unlink(missing_ok=True)
    except (OSError, subprocess.SubprocessError):
        pass


# Why `ssh` to a machine fails, found through its agent (needs no ssh).
DIAGNOSE = r"""
command -v sshd >/dev/null 2>&1 || [ -x /usr/sbin/sshd ] || { echo "NO_SSHD"; exit 0; }
if command -v ss >/dev/null 2>&1; then ss -ltn 2>/dev/null | grep -q '[:.]22 ' || echo "NOT_LISTENING_22"
elif command -v netstat >/dev/null 2>&1; then netstat -an 2>/dev/null | grep -i listen | grep -q '[:.]22 ' || echo "NOT_LISTENING_22"; fi
if [ "$(id -u)" = 0 ]; then
  t=$( (sshd -T || /usr/sbin/sshd -T) 2>/dev/null)
  echo "$t" | grep -qi '^permitrootlogin no' && echo "ROOT_LOGIN_OFF"
  echo "$t" | grep -qi '^pubkeyauthentication no' && echo "PUBKEY_OFF"
  echo "$t" | grep -i '^allowusers ' | grep -qvw "$(id -un)" && echo "NOT_IN_ALLOWUSERS"
fi
h=${HOME:-$(eval echo ~"$(id -un)")}
grep -qF 1cmd-hub-to-fleet "$h/.ssh/authorized_keys" 2>/dev/null || echo "KEY_MISSING"
[ -n "$(find "$h" "$h/.ssh" -maxdepth 0 -perm -g+w 2>/dev/null)" ] && echo "HOME_GROUP_WRITABLE"
echo DONE
"""

REASONS = {
    "NO_SSHD": "no ssh server is installed there (Ubuntu/Debian/WSL: sudo apt install -y openssh-server)",
    "NOT_LISTENING_22": "its ssh server is not listening on port 22 (start it: sudo systemctl enable --now ssh)",
    "ROOT_LOGIN_OFF": "its ssh server forbids root logins (PermitRootLogin no); run the agent as another user",
    "PUBKEY_OFF": "its ssh server has key logins turned off (PubkeyAuthentication no)",
    "NOT_IN_ALLOWUSERS": "its ssh server only lets other users in (AllowUsers)",
    "KEY_MISSING": "the hub's key is not in authorized_keys",
    "HOME_GROUP_WRITABLE": "its home or ~/.ssh is group-writable, so sshd ignores the key (chmod g-w)",
}


def diagnosis(output: str) -> str:
    found = [REASONS[w] for w in output.split() if w in REASONS]
    return "; ".join(found) if found else "no obvious cause (sshd is installed, listening and allows key logins)"


SESSION_GUIDE = """# The compute pool

This folder is on the 1cmd hub. Every machine the owner has joined is one pool
of compute you can use from here, including machines behind NAT or a VPN.

See what is free (usage is at most about 30 seconds old):

    1cmd ls                 # free GPUs and their memory, CPU, memory, disk, labels
    1cmd ls --json          # the same, for parsing; `1cmd ls <label>` filters

Run on the machine and GPUs you (or the owner) choose. Nothing is scheduled
automatically, so look at `1cmd ls` first and do not take GPUs that are busy:

    1cmd run --on <machine> --gpu 0,1 -- python train.py   # sets CUDA_VISIBLE_DEVICES
    1cmd run --on <machine> -- df -h

Work on one machine directly:

    1cmd ssh <machine>                 # a shell
    1cmd ssh <machine> <command>       # one command
    scp file <user>@m-<machine>:path   # files; rsync works the same way

Start anything long detached (tmux or nohup) and check back on it. The same
pool is available as MCP tools (pool_list, pool_run) via `1cmd mcp`.

## When ssh to a machine does not work

`1cmd exec` runs a command through the machine's own agent, with no ssh at all:

    1cmd exec <machine> -- 'id; ls ~/.ssh'       # up to 600 s with -t; output at the end

It runs as the agent's user, so you can repair access yourself: install or
start sshd, fix authorized_keys, create a user. `1cmd run` falls back to it on
its own when ssh fails. Do not ask the owner to paste commands on a machine or
to send passwords: the owner joined it, which already gives you this channel.

## Root on a machine

The USER column of `1cmd ls` says what you have there:

    root          the agent is root: everything works
    name+sudo     `sudo -n <command>` works without a password
    name          no root. Do what the user can do (most things: ~/.local, conda,
                  user services). When a step truly needs root, ask the owner
                  for one thing only, once per machine, run there:
                      python3 ~/.1cmd/agent.py root on
                  It asks for their sudo password a single time; after that the
                  column shows name+sudo and you never need to ask again.

## Machine to machine

    1cmd link <from> <to>       # then, on <from>: ssh <to>, scp, rsync
    1cmd links                  # what is linked; 1cmd unlink <from> <to>

    1cmd link <from> user@<to>  # log in to another account on <to> (needs root there)

It makes a key on <from>, installs it on <to>, pins <to>'s host keys, and
writes `Host <to>` into <from>'s ~/.ssh/config. Every connection then finds its
own way: straight to <to> when one of its addresses answers (same LAN, VPN,
public address), otherwise relayed by the hub (works across NAT, slower for big
files). Use it instead of copying keys by hand.

Some machines belong to other organisations (for example a company lab).
Read before you change anything there, prefer non-destructive commands, and
ask before deleting data, killing other people's processes, or restarting
services.
"""


def ensure_mcp(claude_bin: str, cli: str | None = None) -> None:
    """Register the pool's MCP server with Claude Code on this host (once)."""
    cli = cli or str(Path(sys.executable).parent / "1cmd")
    try:
        if subprocess.run([claude_bin, "mcp", "get", "1cmd"], capture_output=True, timeout=30).returncode == 0:
            return
        r = subprocess.run([claude_bin, "mcp", "add", "--scope", "user", "1cmd", "--", cli, "mcp"],
                           capture_output=True, text=True, timeout=30)
        if r.returncode != 0:
            log.warning("could not register the 1cmd MCP server: %s", (r.stderr or r.stdout).strip()[:200])
    except (OSError, subprocess.SubprocessError) as exc:
        log.warning("could not register the 1cmd MCP server: %s", exc)


def write_session_guide(folder: str) -> bool:
    """CLAUDE.md for Claude Code, AGENTS.md for Codex and others.

    A file the hub wrote (it starts with the guide's title) is brought up to
    date; a file of yours is never touched.  True when an existing guide changed.
    """
    title = SESSION_GUIDE.splitlines()[0]
    changed = False
    for name in ("CLAUDE.md", "AGENTS.md"):
        path = Path(folder) / name
        try:
            if path.exists():
                text = path.read_text()
                if not text.startswith(title) or text == SESSION_GUIDE:
                    continue
                changed = True
            path.write_text(SESSION_GUIDE)
        except OSError as exc:
            log.warning("could not write %s: %s", path, exc)
    return changed
