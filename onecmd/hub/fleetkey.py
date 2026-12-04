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
    """Idempotent shell command that authorizes *pubkey* for the agent's user."""
    q = shlex.quote(pubkey)
    return ("umask 077; mkdir -p ~/.ssh && touch ~/.ssh/authorized_keys && "
            f"(grep -qF {shlex.quote(KEY_COMMENT)} ~/.ssh/authorized_keys || "
            f"echo {q} >> ~/.ssh/authorized_keys) && echo ok")


SESSION_GUIDE = """# Working on the fleet from this session

This folder is on the 1cmd hub. The hub reaches every machine in the fleet,
including ones behind NAT or a VPN, through its agents.

- `1cmd ls` lists machines, the user to log in as, and whether they are online.
- `1cmd ssh <machine>` opens a shell on one; `1cmd ssh <machine> <command>`
  runs one command there, e.g. `1cmd ssh hgx-a800-22 nvidia-smi`.
- Files: `scp -o ProxyCommand="1cmd connect %h" file <user>@m-<machine>:path`,
  or simply `ssh <user>@m-<machine>` / `scp ... <user>@m-<machine>:...`.

Some machines belong to other organisations (for example a company lab).
Read before you change anything there, prefer non-destructive commands, and
ask before deleting data, killing other people's processes, or restarting
services.
"""


def write_session_guide(folder: str) -> None:
    path = Path(folder) / "CLAUDE.md"
    if not path.exists():
        try:
            path.write_text(SESSION_GUIDE)
        except OSError as exc:
            log.warning("could not write %s: %s", path, exc)
