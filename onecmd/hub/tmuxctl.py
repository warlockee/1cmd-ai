"""Named, detached tmux sessions that each run exactly one command.

Every session is created with ``remain-on-exit`` so that after the command
exits we can still read its last screen and its exit status.  There is no
shell in the pane: keys sent to it only ever reach the command itself.

All tmux calls use argv lists (never a shell string).
"""
from __future__ import annotations

import logging
import os
import re
import signal
import subprocess
import time
from dataclasses import dataclass

log = logging.getLogger(__name__)

PREFIX = "1cmd-"
_NAME_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,31}$")
_TIMEOUT = 15
_COLS, _ROWS = 200, 50
_ENV_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


def valid_name(name: str) -> bool:
    return bool(_NAME_RE.match(name))


def _target(name: str) -> str:
    if not valid_name(name):
        raise ValueError(f"invalid session name: {name!r}")
    # "=" forces an exact session-name match (no prefix matching); the
    # trailing ":" makes it a window/pane target (the session's active pane).
    return f"={PREFIX}{name}:"


def _tmux(*args: str) -> tuple[int, str]:
    try:
        proc = subprocess.run(["tmux", *args], capture_output=True, text=True,
                              timeout=_TIMEOUT, shell=False)
    except (subprocess.TimeoutExpired, OSError) as exc:
        log.warning("tmux %s failed: %s", args[:2], exc)
        return 1, ""
    return proc.returncode, proc.stdout


@dataclass(frozen=True)
class PaneState:
    dead: bool
    exit_status: int | None


def start(name: str, argv: list[str], cwd: str | None = None,
          unset_env: tuple[str, ...] = ()) -> bool:
    """Start *argv* in a new detached session.  Replaces any existing one."""
    target = _target(name)
    if not argv:
        raise ValueError("argv is empty")
    for key in unset_env:
        if not _ENV_KEY_RE.match(key):
            raise ValueError(f"invalid env name: {key!r}")
    kill(name)
    # The pane inherits the tmux server's environment, not ours, so variables
    # are removed with env(1) in front of the command.
    cmd = ["env", *[a for k in unset_env for a in ("-u", k)], *argv]
    # One tmux invocation: create the session (with a throwaway default
    # shell), turn on remain-on-exit, then replace the shell with the command.
    # Setting the option before the command exists means even an instant exit
    # leaves its screen and status readable.
    respawn = ["respawn-pane", "-k", "-t", target]
    if cwd:
        respawn += ["-c", cwd]
    args = ["new-session", "-d", "-s", f"{PREFIX}{name}",
            "-x", str(_COLS), "-y", str(_ROWS),
            ";", "set-option", "-t", target, "remain-on-exit", "on",
            ";", *respawn, "--", *cmd]
    rc, _ = _tmux(*args)
    return rc == 0


def state(name: str) -> PaneState | None:
    """Return the pane state, or None if the session does not exist."""
    rc, out = _tmux("list-panes", "-t", _target(name), "-F",
                    "#{pane_dead} #{pane_dead_status}")
    if rc != 0 or not out.strip():
        return None
    parts = out.splitlines()[0].split()
    dead = parts[0] == "1"
    status: int | None = None
    if dead and len(parts) > 1:
        try:
            status = int(parts[1])
        except ValueError:
            status = None
    return PaneState(dead=dead, exit_status=status)


def capture(name: str) -> str:
    """Screen text plus a little scrollback, wrapped lines joined.

    Scrollback is included because tmux pushes the last output line off the
    visible screen when it prints its "Pane is dead" notice.  Runs of blank
    lines are collapsed to one.
    """
    rc, out = _tmux("capture-pane", "-t", _target(name), "-p", "-J", "-S", "-200")
    if rc != 0:
        return ""
    lines: list[str] = []
    for line in out.splitlines():
        line = line.rstrip()
        if line or (lines and lines[-1]):
            lines.append(line)
    return "\n".join(lines).strip("\n")


def send_text(name: str, text: str) -> bool:
    """Type *text* literally (no key-name parsing, no Enter)."""
    rc, _ = _tmux("send-keys", "-t", _target(name), "-l", "--", text)
    return rc == 0


def send_enter(name: str) -> bool:
    rc, _ = _tmux("send-keys", "-t", _target(name), "Enter")
    return rc == 0


def pane_pid(name: str) -> int | None:
    rc, out = _tmux("list-panes", "-t", _target(name), "-F", "#{pane_dead} #{pane_pid}")
    parts = out.split()
    if rc != 0 or len(parts) < 2 or parts[0] == "1":
        return None
    try:
        return int(parts[1])
    except ValueError:
        return None


def _gone(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return True
    except PermissionError:
        return False
    return False


def kill(name: str, wait: float = 5.0) -> None:
    """Kill the session and wait for its command to actually exit.

    Waiting matters: Claude refuses to reattach a Remote Control session
    while the previous server process is still shutting down.
    """
    pid = pane_pid(name)
    _tmux("kill-session", "-t", _target(name).rstrip(":"))
    if pid is None:
        return
    deadline = time.time() + wait
    termed = False
    while time.time() < deadline:
        if _gone(pid):
            return
        if not termed and time.time() > deadline - wait / 2:
            try:
                os.kill(pid, signal.SIGTERM)
            except OSError:
                return
            termed = True
        time.sleep(0.1)
    log.warning("process %d of session %s did not exit in %.0fs", pid, name, wait)


class Screen:
    """Adapter so onecmd.terminal.stable.wait_stable can watch a session."""

    def capture(self, term_id: str) -> str | None:
        return capture(term_id) or None
