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


SESSION_GUIDE = """# The compute pool

This folder is on the 1cmd hub. Every machine the owner has joined is one pool
of compute you can use from here, including machines behind NAT or a VPN.

See what is free (usage is at most about 30 seconds old):

    1cmd ls                 # free GPUs and their memory, CPU, memory, disk, labels
    1cmd ls --json          # the same, for parsing; `1cmd ls <label>` filters

Run where it fits, without choosing a machine yourself:

    1cmd run --gpus 2 -- python train.py       # CUDA_VISIBLE_DEVICES is set for you
    1cmd run --gpus 1 --vram 40 --label llm-train -- ./eval.sh
    1cmd pick --gpus 4 --model h100            # only name a machine that fits

Filters: --gpus N, --vram GB (free, per GPU), --model, --mem GB, --disk GB,
--label, --on <machine>. A pick holds its GPUs for two minutes, so jobs you
start one after another land on different GPUs.

Work on one machine directly:

    1cmd ssh <machine>                 # a shell
    1cmd ssh <machine> <command>       # one command
    scp file <user>@m-<machine>:path   # files; rsync works the same way

Start anything long detached (tmux or nohup) and check back on it. The same
pool is available as MCP tools (pool_list, pool_pick, pool_run) via `1cmd mcp`.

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


def write_session_guide(folder: str) -> None:
    # CLAUDE.md for Claude Code, AGENTS.md for Codex and others; never overwrite yours.
    for name in ("CLAUDE.md", "AGENTS.md"):
        path = Path(folder) / name
        if not path.exists():
            try:
                path.write_text(SESSION_GUIDE)
            except OSError as exc:
                log.warning("could not write %s: %s", path, exc)
