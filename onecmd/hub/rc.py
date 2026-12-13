"""Keep `claude remote-control` servers running, one tmux session per spec.

tick() is called periodically.  For each configured session it:
  - starts it if missing or exited (with --continue when it was alive within
    the window in which Claude can still reattach, so the phone keeps the
    same conversation)
  - answers the one-time "Enable Remote Control? (y/n)" prompt
  - answers "Trust <folder>? [y/N]" if the session is configured trust = true,
    otherwise tells the user the session is waiting on it
  - gives up after repeated quick deaths and reports, instead of looping
"""
from __future__ import annotations

import logging
import re
import threading
import time
from dataclasses import dataclass
from typing import Callable, Protocol

from onecmd.hub import claude_cli, tmuxctl
from onecmd.hub.config import SessionSpec

log = logging.getLogger(__name__)

CONTINUE_WINDOW = 3.5 * 3600     # Claude allows roughly 4 hours
QUICK_DEATH = 90.0               # died this soon after start = failed start
MAX_QUICK_DEATHS = 3
# Matched against the last line on screen only, so an already-answered
# prompt further up is never answered twice.
_ENABLE_PROMPT_RE = re.compile(r"enable remote control\?.*\(y/n\)\s*$", re.IGNORECASE)
_TRUST_PROMPT_RE = re.compile(r"^trust .+\? \[y/n\]\s*$", re.IGNORECASE)
_YESNO_RE = re.compile(r"(\[y/n\]|\(y/n\))\s*$", re.IGNORECASE)


class Notice(str):
    """A message for the user, optionally with reply buttons [(label, data)]."""
    buttons: list[tuple[str, str]] | None = None

    @classmethod
    def with_buttons(cls, text: str, buttons: list[tuple[str, str]]) -> "Notice":
        n = cls(text)
        n.buttons = buttons
        return n


def last_line(screen: str) -> str:
    lines = [l.strip() for l in screen.splitlines() if l.strip()]
    return lines[-1] if lines else ""


class KV(Protocol):
    def get(self, key: str) -> str | None: ...
    def set(self, key: str, value: str, expire: int = 0) -> None: ...


def tmux_name(name: str) -> str:
    return f"rc-{name}"


@dataclass
class _Runtime:
    started_at: float = 0.0
    used_continue: bool = False
    quick_deaths: int = 0
    gave_up: bool = False
    seen: bool = False            # started by us or found already running
    told_waiting: str = ""        # prompt we already reported
    restarts: int = 0
    last_exit: str = ""


@dataclass(frozen=True)
class SessionStatus:
    name: str
    dir: str
    state: str          # "running" | "waiting" | "exited" | "stopped" | "failing"
    uptime: float
    restarts: int
    last_exit: str


class Supervisor:
    def __init__(self, specs: tuple[SessionSpec, ...], claude_bin: str, store: KV,
                 *, clock: Callable[[], float] = time.time) -> None:
        self._specs = {s.name: s for s in specs}
        self._claude = claude_bin
        self._store = store
        self._clock = clock
        self._rt = {s.name: _Runtime() for s in specs}
        self._lock = threading.RLock()   # tick() and chat commands run in different threads

    # -- helpers ------------------------------------------------------------

    def names(self) -> list[str]:
        return list(self._specs)

    def _last_alive(self, name: str) -> float:
        try:
            return float(self._store.get(f"rc.last_alive.{name}") or 0)
        except ValueError:
            return 0.0

    def _argv(self, spec: SessionSpec, use_continue: bool) -> list[str]:
        argv = [self._claude, "remote-control", "--name", spec.name]
        if spec.permission_mode:
            argv += ["--permission-mode", spec.permission_mode]
        if use_continue:
            argv.append("--continue")
        return argv

    def _start(self, spec: SessionSpec, use_continue: bool) -> bool:
        rt = self._rt[spec.name]
        ok = tmuxctl.start(tmux_name(spec.name), self._argv(spec, use_continue),
                           cwd=spec.dir, unset_env=claude_cli.SHADOWING_ENV)
        rt.started_at = self._clock()
        rt.used_continue = use_continue
        rt.seen = True
        rt.told_waiting = ""
        return ok

    def _answer(self, name: str, text: str) -> None:
        tmuxctl.send_text(tmux_name(name), text)
        tmuxctl.send_enter(tmux_name(name))

    def _handle_prompt(self, spec: SessionSpec, rt: _Runtime) -> str | None:
        """Deal with a y/n prompt on screen.  Returns a message for the user, if any."""
        line = last_line(tmuxctl.capture(tmux_name(spec.name)))
        if not _YESNO_RE.search(line):
            return None
        if _ENABLE_PROMPT_RE.search(line):
            self._answer(spec.name, "y")
            return None
        if _TRUST_PROMPT_RE.search(line) and spec.trust:
            self._answer(spec.name, "y")
            return None
        if rt.told_waiting == line:
            return None
        rt.told_waiting = line
        is_trust = bool(_TRUST_PROMPT_RE.search(line))
        hint = (f"Tap Trust if this is your folder (same as .keys {spec.name} y)."
                if is_trust else f"Answer with the buttons or .keys {spec.name} <y or n>.")
        text = (f"Session {spec.name} is waiting for an answer and will not show up in the "
                f"Claude app until you reply:\n{line[:300]}\n{hint}")
        yes, no = ("Trust", "Don't trust") if is_trust else ("Yes", "No")
        return Notice.with_buttons(text, [(yes, f"keys:{spec.name}:y"), (no, f"keys:{spec.name}:n")])

    # -- public -------------------------------------------------------------

    def tell(self, name: str, text: str) -> bool:
        """Type a note into a running session, unless it is stopped or waiting at a y/n prompt."""
        if self.spec(name) is None or tmuxctl.state(tmux_name(name)) is None:
            return False
        if _YESNO_RE.search(last_line(tmuxctl.capture(tmux_name(name)))):
            return False
        self._answer(name, text)
        return True

    def add(self, spec: SessionSpec) -> bool:
        """Add a session; it is started on the next tick.  False if the name is taken."""
        with self._lock:
            if spec.name in self._specs:
                return False
            self._specs[spec.name] = spec
            self._rt[spec.name] = _Runtime()
            return True

    def update(self, spec: SessionSpec) -> bool:
        """Change a session's settings; takes effect at its next (re)start."""
        with self._lock:
            if spec.name not in self._specs:
                return False
            self._specs[spec.name] = spec
            return True

    def remove(self, name: str) -> bool:
        with self._lock:
            if self._specs.pop(name, None) is None:
                return False
            self._rt.pop(name, None)
        tmuxctl.kill(tmux_name(name))
        return True

    def spec(self, name: str) -> SessionSpec | None:
        return self._specs.get(name)

    def tick(self) -> list[str]:
        """Reconcile every session.  Returns messages worth telling the user."""
        with self._lock:
            return self._tick()

    def _tick(self) -> list[str]:
        events: list[str] = []
        now = self._clock()
        for name, spec in list(self._specs.items()):
            rt = self._rt[name]
            if rt.gave_up:
                continue
            st = tmuxctl.state(tmux_name(name))

            if st is not None and not st.dead:
                self._store.set(f"rc.last_alive.{name}", str(now))
                if not rt.seen:          # running from before this hub process
                    rt.seen = True
                    rt.started_at = now - QUICK_DEATH - 1
                if now - rt.started_at > QUICK_DEATH:
                    rt.quick_deaths = 0
                msg = self._handle_prompt(spec, rt)
                if msg:
                    events.append(msg)
                continue

            first_start = not rt.seen
            if st is not None:   # exited: remember why before replacing it
                screen = tmuxctl.capture(tmux_name(name))
                tail = " | ".join([l.strip() for l in screen.splitlines() if l.strip()][-3:])
                rt.last_exit = f"exit {st.exit_status}: {tail}"[:400]

            quick = not first_start and now - rt.started_at <= QUICK_DEATH
            if quick and rt.used_continue:
                # --continue had nothing to reattach to; start fresh, not a failure.
                self._start(spec, use_continue=False)
                continue
            if quick:
                rt.quick_deaths += 1
                if rt.quick_deaths >= MAX_QUICK_DEATHS:
                    rt.gave_up = True
                    events.append(
                        f"Session {name} keeps exiting right after start; stopped retrying.\n"
                        f"{rt.last_exit}\nFix it, then send .restart {name}")
                    continue

            # Reattach once after a crash. A reattached run is a single conversation
            # (no new ones can be opened under it); when it ends, go back to a
            # normal server instead of reattaching again.
            use_continue = ((now - self._last_alive(name)) < CONTINUE_WINDOW
                            and not rt.used_continue)
            if not self._start(spec, use_continue):
                rt.gave_up = True
                events.append(f"Could not start session {name} (tmux failed).")
                continue
            if not first_start:
                rt.restarts += 1
                if not quick:
                    events.append(f"Session {name} had stopped; restarted it."
                                  + (" Reattached to the same conversation." if use_continue else ""))
        return events

    def restart(self, name: str) -> bool:
        with self._lock:
            return self._restart(name)

    def _restart(self, name: str) -> bool:
        spec = self._specs.get(name)
        if spec is None:
            return False
        rt = self._rt[name]
        rt.gave_up = False
        rt.quick_deaths = 0
        rt.restarts += 1
        return self._start(spec, use_continue=False)

    def stop_all(self) -> None:
        for name in self._specs:
            tmuxctl.kill(tmux_name(name))

    def status(self) -> list[SessionStatus]:
        out: list[SessionStatus] = []
        now = self._clock()
        for name, spec in list(self._specs.items()):
            rt = self._rt.get(name) or _Runtime()
            st = tmuxctl.state(tmux_name(name))
            if rt.gave_up:
                state = "failing"
            elif st is None:
                state = "stopped"
            elif st.dead:
                state = "exited"
            elif _YESNO_RE.search(last_line(tmuxctl.capture(tmux_name(name)))):
                state = "waiting"
            else:
                state = "running"
            uptime = now - rt.started_at if state == "running" and rt.started_at else 0.0
            out.append(SessionStatus(name=name, dir=spec.dir, state=state, uptime=uptime,
                                     restarts=rt.restarts, last_exit=rt.last_exit))
        return out
