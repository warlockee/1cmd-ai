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


def install_command(pubkey: str, shell: str = "sh") -> str:
    """Idempotent shell command that authorizes *pubkey* for the agent's user.

    The home directory comes from the user database, not $HOME: an agent
    running as a system service may have no HOME, and then ~ stays a literal
    "~" (a directory of that name used to be created instead of ~/.ssh).
    """
    if is_windows(shell):
        text = INSTALL_WINDOWS.replace("__SSHVER__", OPENSSH_WIN[0])
        for arch, digest in OPENSSH_WIN[1].items():
            text = text.replace(f"__SUM_{arch}__", digest)
        return text.replace("__COMMENT__", KEY_COMMENT).replace("__KEY__", pubkey.replace("'", "''"))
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

_WIN_FIX = ("on that machine, in a PowerShell window, saying Yes to the prompt: "
            "& ~\\.1cmd\\python\\python.exe ~\\.1cmd\\agent.py service")

REASONS = {
    "NO_SSHD": "no ssh server is installed there (Ubuntu/Debian/WSL: sudo apt install -y openssh-server)",
    "NOT_LISTENING_22": "its ssh server is not listening on port 22 (start it: sudo systemctl enable --now ssh)",
    "ROOT_LOGIN_OFF": "its ssh server forbids root logins (PermitRootLogin no); run the agent as another user",
    "PUBKEY_OFF": "its ssh server has key logins turned off (PubkeyAuthentication no)",
    "NOT_IN_ALLOWUSERS": "its ssh server only lets other users in (AllowUsers)",
    "KEY_MISSING": "the hub's key is not in authorized_keys",
    "HOME_GROUP_WRITABLE": "its home or ~/.ssh is group-writable, so sshd ignores the key (chmod g-w)",
    "WIN_SSHD_NEEDS_ADMIN": "Windows has no ssh server running there, and the agent has no administrator rights "
                            "to set one up. Fix %s" % _WIN_FIX,
    "WIN_ADMIN_NOT_ELEVATED": "its user is an administrator, and Windows takes the keys of administrators from a "
                              "file the agent cannot write without administrator rights. Fix %s" % _WIN_FIX,
    "WIN_SSHD_DOWN": "Windows' ssh server is not running there, although the agent may start it",
    "WIN_SSHD_INSTALL_FAILED": "the ssh server for Windows could not be installed there (the download from "
                               "github.com/PowerShell/Win32-OpenSSH, or its setup script, failed)",
}


def is_windows(shell: str) -> bool:
    """A machine's agent says what it runs commands with: sh, or PowerShell on Windows."""
    return shell in ("powershell", "pwsh")


_PS_WHO = r"""$admin = ([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent()).IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)
$member = [bool](whoami /groups /fo csv /nh | Select-String -SimpleMatch 'S-1-5-32-544')
$ssh = Join-Path $env:ProgramData 'ssh'
# Windows reads the keys of every member of Administrators from one shared file.
$f = if ($member) { Join-Path $ssh 'administrators_authorized_keys' } else { Join-Path $env:USERPROFILE '.ssh\authorized_keys' }
"""

# Windows usually has no ssh server running, so the hub sets one up (an agent
# with administrator rights can): Microsoft's OpenSSH for Windows, from its
# release page, checked against the checksum here.  (Windows can also install
# it as an optional feature, but that goes through Windows Update, takes
# minutes and fails on many managed machines.)  A server the hub starts
# listens on the machine itself only: the hub reaches it through the agent,
# and nothing new is open to the network.  One that already runs is left as
# it is.  To remove it later: C:\Program Files\OpenSSH\uninstall-sshd.ps1.
OPENSSH_WIN = ("10.4.0.0p1-Preview", {"Win64": "b67ff8becd203502190ec42ac7787c24c2cd3325ed7700485fe7a1c83d2a7957",
                                      "Win32": "4f7218ec8f1df9217ed17fbfaf16057d7d40559a04eeae710ce234feabbd618b",
                                      "ARM64": "d2b1928225479fec9e0c938f527fdb5ed676446cca1bbcc5af84aca1f272842e"})

INSTALL_WINDOWS = r"""$ErrorActionPreference = 'Stop'
""" + _PS_WHO + r"""$svc = Get-Service sshd -ErrorAction SilentlyContinue
if (-not $svc -or $svc.Status -ne 'Running') {
  if (-not $admin) { 'WIN_SSHD_NEEDS_ADMIN'; exit 3 }
  if (-not $svc) {
    $cpu = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
    $arch = switch ($cpu) { 'ARM64' { 'ARM64' } 'x86' { 'Win32' } default { 'Win64' } }
    $sums = @{ Win64 = '__SUM_Win64__'; Win32 = '__SUM_Win32__'; ARM64 = '__SUM_ARM64__' }
    $ProgressPreference = 'SilentlyContinue'
    [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
    $zip = Join-Path $env:TEMP '1cmd-openssh.zip'
    Invoke-WebRequest -UseBasicParsing "https://github.com/PowerShell/Win32-OpenSSH/releases/download/__SSHVER__/OpenSSH-$arch.zip" -OutFile $zip
    $sum = [BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash([IO.File]::ReadAllBytes($zip))) -replace '-', ''
    if ($sum -ne $sums[$arch]) { Remove-Item $zip; 'WIN_SSHD_INSTALL_FAILED checksum'; exit 5 }
    $dest = Join-Path $env:ProgramFiles 'OpenSSH'
    $tmp = "$dest.new"
    if (Test-Path $tmp) { Remove-Item -Recurse -Force $tmp }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [IO.Compression.ZipFile]::ExtractToDirectory($zip, $tmp)
    if (Test-Path $dest) { Remove-Item -Recurse -Force $dest }
    Move-Item (Join-Path $tmp "OpenSSH-$arch") $dest
    Remove-Item -Recurse -Force $tmp, $zip
    & (Join-Path $dest 'install-sshd.ps1') | Out-Null
    if (-not (Get-Service sshd -ErrorAction SilentlyContinue)) { 'WIN_SSHD_INSTALL_FAILED service'; exit 5 }
  }
  Start-Service sshd                      # the first start writes the config and the host keys
  $cfg = Join-Path $ssh 'sshd_config'
  $lines = @(Get-Content $cfg)
  if (-not ($lines -match '^\s*ListenAddress\s')) {
    Set-Content -Path $cfg -Encoding ascii -Value (@('# 1cmd started this server: it listens on this machine only; the hub reaches it through the agent.', 'ListenAddress 127.0.0.1') + $lines)
    Restart-Service sshd
  }
  Set-Service sshd -StartupType Automatic
}
if ($member -and -not $admin) { 'WIN_ADMIN_NOT_ELEVATED'; exit 4 }
New-Item -ItemType Directory -Force -Path (Split-Path $f) | Out-Null
if (-not ((Test-Path $f) -and (Select-String -Path $f -SimpleMatch '__COMMENT__' -Quiet))) { Add-Content -Path $f -Encoding ascii -Value '__KEY__' }
if ($member) { icacls.exe $f /inheritance:r /grant '*S-1-5-32-544:F' /grant '*S-1-5-18:F' | Out-Null }
"ok $f"
Get-ChildItem (Join-Path $ssh 'ssh_host_*_key.pub') -ErrorAction SilentlyContinue | ForEach-Object { $p = (Get-Content $_.FullName -TotalCount 1).Split(' '); "HOSTKEY $($p[0]) $($p[1])" }
exit 0
"""

DIAGNOSE_WINDOWS = _PS_WHO + r"""$svc = Get-Service sshd -ErrorAction SilentlyContinue
if (-not $svc -or $svc.Status -ne 'Running') { if ($admin) { 'WIN_SSHD_DOWN' } else { 'WIN_SSHD_NEEDS_ADMIN' } }
elseif (-not ([Net.NetworkInformation.IPGlobalProperties]::GetIPGlobalProperties().GetActiveTcpListeners() | Where-Object { $_.Port -eq 22 })) { 'NOT_LISTENING_22' }
if ($member -and -not $admin) { 'WIN_ADMIN_NOT_ELEVATED' }
elseif (-not ((Test-Path $f) -and (Select-String -Path $f -SimpleMatch '__COMMENT__' -Quiet))) { 'KEY_MISSING' }
'DONE'
exit 0
"""


def diagnose_command(shell: str = "sh") -> str:
    return DIAGNOSE_WINDOWS.replace("__COMMENT__", KEY_COMMENT) if is_windows(shell) else DIAGNOSE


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

## Windows machines

A machine whose OS in `1cmd ls --json` ("os") is Windows runs commands with
PowerShell, not sh ("shell" says which: powershell is 5.1, pwsh is 7):

    1cmd exec <machine> -- 'Get-ChildItem $HOME; nvidia-smi'
    1cmd run --on <machine> --gpu 0 -- python train.py     # works the same

Write PowerShell there: `$env:NAME = "value"` not `export`, `;` not `&&` (5.1
has no `&&`), `Get-Content`/`Select-String` not cat/grep, paths with `\\`. The
exit code is that of the last command, as in sh. Start anything long detached
with `Start-Process -WindowStyle Hidden` (there is no tmux or nohup). scp
works; rsync does not; `1cmd ssh <machine>` gives cmd.exe (type powershell
there). USER shows `name+admin` when the agent has
administrator rights, which is root: winget, services and the registry work
with no prompt. Without `+admin`, ask the owner once to run, on that machine
in PowerShell: `& ~\\.1cmd\\python\\python.exe ~\\.1cmd\\agent.py service`.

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
