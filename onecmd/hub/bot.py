"""Hub chat commands and the background monitor.

Transport-agnostic: talks to an onecmd.connectors.base.Connector.  Blocking
work (tmux, the claude CLI) runs in worker threads.

Commands (owner only):
  .status            login state + sessions
  .sessions          sessions only
  .login             start re-login; the next message is taken as the code
  .cancel            abandon a login in progress
  .add <name> <folder>   new Remote Control session in that folder
  .remove <name>     stop a session added with .add
  .join              one-line command that adds another machine to this hub
  .invite [reset|off] reusable join line; machines using it wait for your approval
  .approve <machine> / .deny <machine>
  .dash [signout]    link to the resource dashboard in a browser
  .machines          machines that have joined
  .run [-t secs] <machine|label|all> <command>   run a shell command there
  .exec <machine> on|off        allow / forbid commands on a machine (default on)
  .rename <machine> <new name>
  .label <machine> <label>...   /  .unlabel <machine> <label>...
  .forget <machine>  remove a machine
  .mode <name> <mode>   permission mode for a session's new conversations
                     (bypassPermissions = no permission prompts at all)
  .restart <name>    restart one Remote Control session
  .screen <name>     show what is on that session's screen (also: login)
  .keys <name> <text>  type text + Enter into it (answer a prompt)
  .help
"""
from __future__ import annotations

import asyncio
import hmac
import html
import logging
from datetime import datetime, timezone
from typing import Any

from onecmd.auth.owner import OWNER_KEY, check_owner
from onecmd.hub import claude_cli, config as config_mod, login as login_mod, tmuxctl
from onecmd.hub.config import ConfigError, SessionSpec
from onecmd.hub import jobs as jobs_mod
from onecmd.hub.jobs import Broker
from onecmd.hub.login import LoginError, LoginRelay
from onecmd.hub.machines import (DASH_TOKEN_TTL, TOKEN_TTL, Machine, Registry, summarize,
                                 summarize_usage)
from onecmd.hub.rc import Supervisor, tmux_name

log = logging.getLogger(__name__)

CHAT_KEY = "hub.chat_id"
WARNED_KEY = "hub.auth.warned_for"
LOGGED_OUT_KEY = "hub.auth.logged_out_notified"
WARN_HOURS = 24.0
RC_INTERVAL = 30.0
DISK_INTERVAL = 600.0
DISK_FULL = 0.90      # tell the owner when a machine's disk is this full
DISK_REARM = 0.85
AUTH_INTERVAL = 1800.0
OFFLINE_AFTER = 180.0     # a machine is reported offline after this long without a check-in

HELP = (
    "1cmd hub\n"
    ".status — login and sessions\n"
    ".sessions — sessions only\n"
    ".login — sign in to Claude again from here\n"
    ".cancel — abandon a login in progress\n"
    ".join — add a machine (gives you one line to paste on it)\n"
    ".invite — reusable join line for any number of machines\n"
    ".dash — open the resource dashboard in a browser\n"
    ".machines — machines in this hub\n"
    ".run <machine|label|all> <command> — run a shell command (add -t 300 for a longer limit)\n"
    ".exec <machine> on|off — allow or forbid commands on a machine\n"
    ".link <from> [user@]<to> — let one machine ssh to another; .unlink undoes; .links lists\n"
    ".rename <machine> <new name> — rename a machine\n"
    ".label <machine> <label>... — tag a machine (e.g. company); .unlabel removes\n"
    ".machines <label> — only machines with that label\n"
    ".forget <machine> — remove a machine\n"
    ".add <name> <folder> — new session in that folder\n"
    ".remove <name> — stop and forget a session\n"
    ".mode <name> <mode> — e.g. .mode ops bypassPermissions (no permission prompts)\n"
    ".restart <name> — restart a session\n"
    ".screen <name> — show a session's screen (or: login)\n"
    ".keys <name> <text> — type text + Enter into it"
)


def _fmt_duration(seconds: float) -> str:
    seconds = int(max(0, seconds))
    d, rem = divmod(seconds, 86400)
    h, rem = divmod(rem, 3600)
    m = rem // 60
    if d:
        return f"{d}d {h}h"
    if h:
        return f"{h}h {m}m"
    return f"{m}m"


def format_auth(status: claude_cli.AuthStatus, now: datetime | None = None) -> str:
    if not status.ok:
        return f"Claude login: unknown ({status.error})"
    if not status.logged_in:
        return "Claude login: signed out. Send .login"
    if status.method != "claude.ai":
        return (f"Claude login: {status.method or 'unknown method'} — Remote Control "
                "needs a claude.ai sign-in. Send .login")
    left = status.hours_left(now)
    who = f" ({status.email})" if status.email else ""
    if left is None:
        return f"Claude login: ok{who}, expiry unknown"
    if left <= 0:
        return f"Claude login: expired{who}. Send .login"
    return f"Claude login: ok{who}, {_fmt_duration(left * 3600)} left"


def format_sessions(sup: Supervisor) -> str:
    rows = sup.status()
    if not rows:
        return "No sessions configured."
    lines = []
    for s in rows:
        line = f"{s.name}: {s.state}"
        if s.state == "running" and s.uptime:
            line += f", up {_fmt_duration(s.uptime)}"
        if s.restarts:
            line += f", {s.restarts} restart(s)"
        line += f" — {s.dir}"
        if s.state in ("failing", "exited") and s.last_exit:
            line += f"\n  {s.last_exit}"
        lines.append(line)
    return "\n".join(lines)


class Hub:
    def __init__(self, store: Any, supervisor: Supervisor, claude_bin: str,
                 owner_id: int | None = None, relay: LoginRelay | None = None,
                 pair_code: str | None = None, registry: Registry | None = None,
                 public_url: str | None = None, broker: Broker | None = None,
                 fleet_pubkey: str | None = None, verify_ssh: bool = False) -> None:
        self._store = store
        self._verify_ssh = verify_ssh     # after installing the key, check ssh works and say why not
        self._sup = supervisor
        self._claude = claude_bin
        self._relay = relay or LoginRelay(claude_bin)
        self._busy = asyncio.Lock()
        self._pair_code = pair_code
        self._registry = registry
        self._public_url = public_url
        self._broker = broker
        self._fleet_pubkey = fleet_pubkey
        self._tasks: set[asyncio.Task] = set()      # commands in flight
        self._connector: Any = None
        self._was_online: dict[str, bool] = {}
        try:
            from onecmd.hub.web import current_agent_sha
            self._agent_sha = current_agent_sha()[:12]
        except Exception:
            self._agent_sha = ""
        if owner_id is not None:
            store.set(OWNER_KEY, str(owner_id))

    # -- incoming -----------------------------------------------------------

    async def on_message(self, connector: Any, chat_id: str, user_id: str,
                         text: str, raw: Any = None) -> None:
        try:
            uid = int(user_id)
        except ValueError:
            return
        text = (text or "").strip()
        if self._pair_code and self._store.get(OWNER_KEY) is None:
            # Unclaimed hub: stay silent unless the message is the pairing code.
            if not hmac.compare_digest(text.encode(), self._pair_code.encode()):
                return
            text = "/start"
        is_owner, just_registered = check_owner(self._store, uid)
        if not is_owner:
            return
        self._store.set(CHAT_KEY, chat_id)
        if just_registered:
            await self._say(connector, chat_id, "You are now the owner of this hub.\n\n"
                            "Next: .add <name> <folder> to put a Claude session in a folder, "
                            "then open the Claude app.\n\n" + HELP)
            if text in ("", "/start"):
                return
        if not text:
            return
        try:
            async with self._busy:
                await self._dispatch(connector, chat_id, text, raw)
        except Exception as exc:   # never let one message kill the bot
            log.exception("command failed")
            await self._say(connector, chat_id, f"Error: {exc}")

    async def _dispatch(self, connector: Any, chat_id: str, text: str, raw: Any) -> None:
        cmd, _, rest = text.partition(" ")
        if cmd.startswith("."):
            log.info("command %s", cmd)      # the command word only: arguments may be private
        cmd, rest = cmd.lower(), rest.strip()

        if cmd in (".help", "/start", "/help"):
            await self._say(connector, chat_id, HELP)
        elif cmd == ".status":
            status = await asyncio.to_thread(claude_cli.auth_status, self._claude)
            sessions = await asyncio.to_thread(format_sessions, self._sup)
            await self._say(connector, chat_id, format_auth(status) + "\n\n" + sessions)
        elif cmd == ".sessions":
            await self._say(connector, chat_id, await asyncio.to_thread(format_sessions, self._sup))
        elif cmd == ".login":
            await self._login_start(connector, chat_id)
        elif cmd == ".cancel":
            await asyncio.to_thread(self._relay.cancel)
            await self._say(connector, chat_id, "Login cancelled.")
        elif cmd == ".join":
            if self._registry is None or not self._public_url:
                await self._say(connector, chat_id,
                                "This hub has no public address yet. Set public_url "
                                "(an https:// address that reaches it) in ~/.1cmd/hub.toml "
                                "and restart the hub.")
                return
            line = self.join_line()
            from onecmd.hub.web import windows_line
            await self._say(connector, chat_id,
                            "Paste this on the new machine "
                            f"(works once, for {TOKEN_TTL // 60} minutes):\n\n"
                            f"<code>{html.escape(line)}</code>\n\n"
                            "On Windows, in PowerShell:\n\n"
                            f"<code>{html.escape(windows_line(line))}</code>\n\n"
                            "I will tell you here when it has joined.")
        elif cmd == ".invite":
            await self._invite(connector, chat_id, rest)
        elif cmd in (".approve", ".deny"):
            await self._say(connector, chat_id, self._decide(cmd == ".approve", rest))
        elif cmd == ".dash":
            if self._registry is None or not self._public_url:
                await self._say(connector, chat_id, "This hub has no public address yet "
                                "(public_url in ~/.1cmd/hub.toml).")
            elif rest == "signout":
                n = self._registry.end_dash_sessions()
                await self._say(connector, chat_id, f"Signed out {n} browser(s).")
            else:
                token = self._registry.new_dash_token()
                await self._say(connector, chat_id,
                                f"{self._public_url}/dash/login/{token}\n\n"
                                f"Opens the dashboard and keeps that browser signed in for 30 days. "
                                f"The link works once, for {DASH_TOKEN_TTL // 60} minutes; "
                                "do not forward it. .dash signout ends every session.")
        elif cmd == ".machines":
            await self._say(connector, chat_id, html.escape(self._format_machines(rest.strip().lower())))
        elif cmd == ".run":
            await self._run_cmd(connector, chat_id, rest)
        elif cmd == ".exec":
            name, _, flag = rest.partition(" ")
            flag = flag.strip().lower()
            if self._registry is None or not name or flag not in ("on", "off"):
                await self._say(connector, chat_id, "Usage: .exec <machine> on|off")
            elif not self.set_exec(name, flag == "on"):
                await self._say(connector, chat_id, f"No machine named {name!r}. See .machines")
            else:
                await self._say(connector, chat_id, f"{name}: commands from the hub are now {flag}."
                                + ("" if flag == "on" else " Anything queued for it is dropped."))
        elif cmd == ".links":
            links = self._registry.peer_links() if self._registry else []
            await self._say(connector, chat_id, html.escape(
                "\n".join(f"{a} -> {b}" for a, b in links) if links
                else "No links. Make one: .link <from> [user@]<to>"))
        elif cmd in (".link", ".unlink"):
            parts = rest.split()
            if len(parts) != 2:
                await self._say(connector, chat_id, f"Usage: {cmd} &lt;from&gt; [user@]&lt;to&gt;")
            else:
                if cmd == ".link":
                    await self._say(connector, chat_id, html.escape(f"Linking {parts[0]} -> {parts[1]} ..."))
                _, msg = await self.peer_link(cmd[1:], parts[0], parts[1])
                await self._say(connector, chat_id, html.escape(msg))
        elif cmd in (".label", ".unlabel"):
            parts = rest.split()
            if self._registry is None or len(parts) < 2:
                await self._say(connector, chat_id, f"Usage: {cmd} <machine> <label> [label...]")
                return
            result = (self._registry.label(parts[0], add=parts[1:]) if cmd == ".label"
                      else self._registry.label(parts[0], remove=parts[1:]))
            if isinstance(result, str):
                await self._say(connector, chat_id, result)
            else:
                await self._say(connector, chat_id, html.escape(
                    f"{parts[0]}: " + (", ".join(result) if result else "no labels")))
        elif cmd == ".rename":
            old, _, new = rest.partition(" ")
            new = new.strip().lower()
            if self._registry is None or not old or not new:
                await self._say(connector, chat_id, "Usage: .rename <machine> <new name>")
                return
            problem = self.rename_machine(old, new)
            await self._say(connector, chat_id, problem or f"{old} is now {new}.")
        elif cmd == ".forget":
            if rest and self.forget_machine(rest):
                await self._say(connector, chat_id,
                                f"Forgot {rest}. Its agent stops by itself at its next check-in.")
            else:
                await self._say(connector, chat_id, f"No machine named {rest!r}. See .machines")
        elif cmd == ".add":
            await self._add(connector, chat_id, rest)
        elif cmd == ".remove":
            stored = [x for x in config_mod.stored_sessions(self._store) if x.name != rest]
            if rest not in self._sup.names():
                await self._say(connector, chat_id, self._unknown(rest))
            elif len(stored) == len(config_mod.stored_sessions(self._store)):
                await self._say(connector, chat_id,
                                f"{rest} comes from hub.toml; remove it there.")
            else:
                config_mod.save_sessions(self._store, stored)
                await asyncio.to_thread(self._sup.remove, rest)
                await self._say(connector, chat_id, f"Removed {rest}. Its folder is untouched.")
        elif cmd == ".mode":
            await self._set_mode(connector, chat_id, rest)
        elif cmd == ".restart":
            if rest not in self._sup.names():
                await self._say(connector, chat_id, self._unknown(rest))
                return
            ok = await asyncio.to_thread(self._sup.restart, rest)
            await self._say(connector, chat_id,
                            f"Restarting {rest}." if ok else f"Could not start {rest}.")
        elif cmd == ".screen":
            target = self._target(rest)
            if target is None:
                await self._say(connector, chat_id, self._unknown(rest))
                return
            screen = await asyncio.to_thread(tmuxctl.capture, target)
            tail = "\n".join(screen.splitlines()[-40:]) or "(nothing on screen, or not running)"
            await self._say(connector, chat_id, f"<pre>{html.escape(tail)}</pre>")
        elif cmd == ".keys":
            name, _, keys = rest.partition(" ")
            target = self._target(name)
            if target is None or not keys:
                await self._say(connector, chat_id, "Usage: .keys <name> <text>")
                return
            await asyncio.to_thread(tmuxctl.send_text, target, keys)
            await asyncio.sleep(0.3)
            await asyncio.to_thread(tmuxctl.send_enter, target)
            await self._say(connector, chat_id, f"Sent. Check with .screen {name}")
        elif self._relay.awaiting_code and not cmd.startswith("."):
            await self._login_code(connector, chat_id, text, raw)
        else:
            await self._say(connector, chat_id, "Unknown command. Send .help")

    async def _invite(self, connector: Any, chat_id: str, rest: str) -> None:
        if self._registry is None or not self._public_url:
            await self._say(connector, chat_id, "This hub has no public address yet "
                            "(public_url in ~/.1cmd/hub.toml).")
            return
        if rest == "off":
            self._registry.disable_invite()
            await self._say(connector, chat_id, "Invite line turned off. Machines already in stay in.")
            return
        if rest not in ("", "reset"):
            await self._say(connector, chat_id, "Usage: .invite | .invite reset | .invite off")
            return
        line = self.invite_line(reset=rest == "reset")
        from onecmd.hub.web import windows_line
        await self._say(connector, chat_id,
                        "Reusable line for any new machine:\n\n"
                        f"<code>{html.escape(line)}</code>\n\n"
                        "On Windows, in PowerShell:\n\n"
                        f"<code>{html.escape(windows_line(line))}</code>\n\n"
                        + ("A machine that runs it is not in until you approve it here. "
                           "Anyone who has this line can ask, so .invite reset if it leaks."
                           if self._registry._invite_approval else
                           "A machine that runs it joins straight away; I tell you here when it does. "
                           "Anyone who has this line can join, so .invite reset if it leaks."))

    def _decide(self, approve: bool, name: str) -> str:
        if self._registry is None or not name:
            return "Usage: .approve <machine>  or  .deny <machine>"
        pending = {m.name for m in self._registry.list(pending=True)}
        if name not in pending:
            return f"No join request from {name!r}."
        if approve:
            self._registry.approve(name)
            self.install_fleet_key(name)
            self._was_online[name] = True
            return f"{name} is in."
        self._registry.forget(name)
        return f"Denied {name}. Its agent stops at its next check-in."

    async def on_callback(self, connector: Any, chat_id: str, user_id: str,
                          data: str, callback_id: str, raw: Any = None) -> None:
        """Approve / Deny buttons under a join request."""
        try:
            uid = int(user_id)
        except ValueError:
            return
        owner = self._store.get(OWNER_KEY)
        if owner is None or str(uid) != owner:
            return
        try:
            await connector.answer_callback(callback_id)
        except Exception:
            pass
        action, _, name = data.partition(":")
        log.info("button %s for %s", action, name.split(":")[0])
        if action == "keys":
            sess, _, answer = name.partition(":")
            if answer in ("y", "n") and sess in self._sup.names():
                screen = tmuxctl.capture(f"rc-{sess}")
                from onecmd.hub.rc import _YESNO_RE, last_line
                if not _YESNO_RE.search(last_line(screen)):
                    await self._say(connector, chat_id, f"{sess} is no longer waiting for an answer.")
                    return
                tmuxctl.send_text(f"rc-{sess}", answer)
                tmuxctl.send_enter(f"rc-{sess}")
                await self._say(connector, chat_id,
                                f"Answered {answer} for {sess}." + (
                                    " It should appear in the Claude app (Code) in a few seconds."
                                    if answer == "y" else ""))
            return
        if action in ("ok", "no"):
            await self._say(connector, chat_id, self._decide(action == "ok", name))

    def _targets(self, target: str) -> list[Machine]:
        """A machine name wins over a label of the same name; 'all' is every machine."""
        machines = self._registry.list() if self._registry else []
        target = target.lower()
        exact = [m for m in machines if m.name == target]
        if exact:
            return exact
        if target == "all":
            return machines
        return [m for m in machines if target in m.labels]

    async def _run_cmd(self, connector: Any, chat_id: str, rest: str) -> None:
        usage = "Usage: .run [-t seconds] <machine|label|all> <command>"
        timeout = jobs_mod.DEFAULT_TIMEOUT
        parts = rest.split(None, 2)
        if len(parts) == 3 and parts[0] == "-t":
            if not parts[1].isdigit() or not 1 <= int(parts[1]) <= jobs_mod.MAX_TIMEOUT:
                await self._say(connector, chat_id, f"-t takes seconds, 1 to {jobs_mod.MAX_TIMEOUT}.")
                return
            timeout, rest = int(parts[1]), parts[2]
        target, _, command = rest.partition(" ")
        command = command.strip()
        if self._registry is None or self._broker is None:
            await self._say(connector, chat_id, "Remote commands need public_url set on this hub.")
            return
        if not target or not command:
            await self._say(connector, chat_id, usage)
            return
        if len(command) > jobs_mod.MAX_CMD:
            await self._say(connector, chat_id, "That command is too long; put it in a script on the machine.")
            return
        machines = self._targets(target)
        if not machines:
            await self._say(connector, chat_id, f"No machine or label named {target!r}. See .machines")
            return
        go, skipped = self.eligible(machines)
        if len(machines) > 1 or skipped:
            head = f"Running on {len(go)} machine(s)" + (": " + ", ".join(m.name for m in go) if go else "")
            await self._say(connector, chat_id, html.escape("\n".join([head] + skipped)))
        if not go:
            return
        log.info("run on %d machine(s), %d chars", len(go), len(command))
        task = asyncio.create_task(self._run_and_report(connector, chat_id, go, command, timeout))
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def _run_and_report(self, connector: Any, chat_id: str, machines: list[Machine],
                              command: str, timeout: int) -> None:
        async def one(m: Machine) -> None:
            res = await self.run_one(m, command, timeout)
            if res.exit is None:
                text = f"{m.name} — {res.error}"
                await self._say(connector, chat_id, html.escape(text))
                return
            body = res.output.rstrip("\n")
            if len(body) > 3400:                      # one Telegram message per machine
                body = "[... earlier output cut ...]\n" + body[-3400:]
            head = f"{m.name} — exit {res.exit} ({res.seconds:g}s)"
            await self._say(connector, chat_id, html.escape(head)
                            + (f"\n<pre>{html.escape(body)}</pre>" if body else "\n(no output)"))
        await asyncio.gather(*(one(m) for m in machines), return_exceptions=True)

    def bind(self, connector: Any) -> None:
        self._connector = connector

    # -- actions shared by the Telegram commands and the dashboard ---------------

    def join_line(self) -> str | None:
        """A line that adds one machine (works once)."""
        if self._registry is None or not self._public_url:
            return None
        return f"curl -fsSL {self._public_url}/j/{self._registry.new_token()} | sh"

    def invite_line(self, reset: bool = False) -> str | None:
        """The reusable line; made if there is none, replaced if *reset*."""
        if self._registry is None or not self._public_url:
            return None
        key = self._registry.invite_key()
        if reset or key is None:
            key = self._registry.reset_invite()
        return f"curl -fsSL {self._public_url}/j/{key} | sh"

    def rename_machine(self, old: str, new: str) -> str | None:
        """Returns what is wrong, or None when renamed."""
        if self._registry is None:
            return "This hub has no machines."
        problem = self._registry.rename(old, new)
        if problem is None and old in self._was_online:
            self._was_online[new] = self._was_online.pop(old)
        return problem

    def forget_machine(self, name: str) -> bool:
        if self._registry is None:
            return False
        mid = next((m.id for m in self._registry.list() + self._registry.list(pending=True)
                    if m.name == name), None)
        if not self._registry.forget(name):
            return False
        self._was_online.pop(name, None)
        if self._verify_ssh:                    # a later machine of that name is another machine
            from onecmd.hub.fleetkey import unpin_host_keys
            unpin_host_keys(name)
        if mid and self._broker is not None:
            self._broker.drop_machine(mid)
        return True

    def set_exec(self, name: str, on: bool) -> bool:
        if self._registry is None or not self._registry.set_exec(name, on):
            return False
        if on:
            self.install_fleet_key(name)
        elif self._broker is not None:
            for m in self._registry.list():
                if m.name == name:
                    with self._broker._lock:
                        self._broker._queues.pop(m.id, None)
        return True

    def eligible(self, machines: list[Machine]) -> tuple[list[Machine], list[str]]:
        """Split into machines a command can reach now, and why not for the rest."""
        now = self._registry._clock()
        skipped, go = [], []
        for m in machines:
            if not m.exec_ok:
                skipped.append(f"{m.name}: commands are off (.exec {m.name} on)")
            elif not m.online(now):
                skipped.append(f"{m.name}: offline")
            elif self._broker is None or not self._broker.listening(m.id):
                skipped.append(f"{m.name}: its agent is not accepting commands yet "
                               "(still updating, or the hub just restarted; try again in a minute)")
            else:
                go.append(m)
        return go, skipped

    async def run_one(self, m: Machine, command: str, timeout: int) -> "jobs_mod.Result":
        fut = self._broker.submit(m.id, command, timeout)
        try:
            return await asyncio.wait_for(asyncio.wrap_future(fut), timeout + 20)
        except asyncio.TimeoutError:
            self._broker.abandon(fut, "")
            return jobs_mod.Result(None, "", 0.0, f"no answer within {timeout + 20}s; "
                                   "the command may still be running there")

    async def peer_link(self, action: str, src: str, dst: str) -> tuple[bool, str]:
        """link or unlink two machines (see peerlink); the work is done by their agents."""
        if self._registry is None or self._broker is None:
            return False, "Machines are not set up on this hub."
        from onecmd.hub import peerlink
        from onecmd.hub.cli import agent_exec
        try:
            return await asyncio.to_thread(peerlink.do, self._registry, action, src, dst, agent_exec)
        except Exception as exc:                      # never take the bot down with it
            log.exception("%s %s -> %s failed", action, src, dst)
            return False, f"{action} failed: {exc}"

    async def tell_owner(self, text: str) -> None:
        """A line in the owner's Telegram chat (escaped here)."""
        chat_id = self._store.get(CHAT_KEY)
        if chat_id and self._connector is not None:
            try:
                await self._say(self._connector, chat_id, html.escape(text))
            except Exception:
                log.warning("could not tell the owner: %s", text[:80])

    def _format_machines(self, label: str = "") -> str:
        machines = self._registry.list() if self._registry else []
        if label:
            machines = [m for m in machines if label in m.labels]
            if not machines:
                return f"No machines labelled {label}."
        waiting = self._registry.list(pending=True) if self._registry else []
        tail = "".join(f"\n{m.name} — waiting for your approval (.approve {m.name})" for m in waiting)
        if not machines:
            return ("No machines yet. Send .join to add one." + tail).strip()
        now = self._registry._clock()
        lines = []
        for m in machines:
            state = "online" if m.online(now) else f"offline, last seen {_fmt_duration(now - m.last_seen)} ago"
            usage = summarize_usage(m.metrics) if m.online(now) else ""
            if m.online(now) and (m.metrics or {}).get("agent_sha") != self._agent_sha:
                state += " · old agent" + ("" if m.metrics else f" (run once on it: curl -fsSL {self._public_url}/update.sh | sh)")
            tags = f"  [{', '.join(m.labels)}]" if m.labels else ""
            if not m.exec_ok:
                tags += "  (commands off)"
            lines.append(f"{m.name}{tags} — {state}\n  {summarize(m.inventory)}"
                         + (f"\n  now: {usage}" if usage else ""))
        return "\n".join(lines) + tail

    def install_fleet_key(self, name: str) -> bool:
        """Queue installing the hub's ssh key on a machine (no-op if already there)."""
        if not (self._broker and self._registry and self._fleet_pubkey):
            return False
        m = next((m for m in self._registry.list() if m.name == name), None)
        if m is None or not m.exec_ok:
            return False
        from onecmd.hub.fleetkey import install_command, is_windows
        shell = str(m.inventory.get("shell") or "sh")
        # On Windows this may first have to install the ssh server, which takes minutes.
        fut = self._broker.submit(m.id, install_command(self._fleet_pubkey, shell), 600 if is_windows(shell) else 30)
        if self._verify_ssh:
            try:
                task = asyncio.get_running_loop().create_task(self._check_ssh(name, m.inventory.get("user") or "", fut))
                self._tasks.add(task)
                task.add_done_callback(self._tasks.discard)
                return True
            except RuntimeError:          # no loop here: just log failures
                pass

        def done(f):
            r = f.result()
            if r.exit != 0:
                log.warning("ssh key install on %s: exit %s %s", name, r.exit, (r.error or r.output)[-200:])
        fut.add_done_callback(done)
        return True

    async def _ssh_error(self, name: str, user: str) -> str | None:
        """None when `ssh` to the machine works; otherwise what ssh itself said."""
        import sys
        from pathlib import Path
        cli = str(Path(sys.executable).parent / "1cmd")
        dest = f"{user}@m-{name}" if user else f"m-{name}"
        try:
            proc = await asyncio.create_subprocess_exec(
                "ssh", "-o", "BatchMode=yes", "-o", "ConnectTimeout=25", "-o", f"ProxyCommand={cli} connect %n",
                dest, "true", stdin=asyncio.subprocess.DEVNULL,
                stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE)
            _, err = await asyncio.wait_for(proc.communicate(), 60)
        except (OSError, asyncio.TimeoutError) as exc:
            return f"no answer ({type(exc).__name__})"
        if proc.returncode == 0:
            return None
        lines = [l.strip() for l in err.decode("utf-8", "replace").splitlines() if l.strip()]
        # ssh's own last word is often "Connection closed"; what the server said is the line before.
        said = [l for l in lines if not l.startswith(("Connection closed", "kex_exchange", "@", "**"))]
        return (said or lines or ["it failed without a message"])[-1][:240]

    async def _check_ssh(self, name: str, user: str, fut) -> None:
        """After installing the hub's key: does `1cmd ssh` work?  If not, find out why and say so."""
        from onecmd.hub.fleetkey import diagnose_command, diagnosis
        try:
            r = await asyncio.wait_for(asyncio.wrap_future(fut), 900)
        except asyncio.TimeoutError:
            return
        if r.exit != 0:
            log.warning("ssh key install on %s: exit %s %s", name, r.exit, (r.error or r.output)[-200:])
        from onecmd.hub.fleetkey import pin_host_keys
        await asyncio.to_thread(pin_host_keys, name, r.output or "")
        said = ""
        for _ in range(2):                 # sshd may still be reading the new key
            said = await self._ssh_error(name, user)
            if said is None:
                return
            await asyncio.sleep(5)
        m = next((m for m in self._registry.list() if m.name == name), None)
        why = "it did not answer"
        if m is not None and self._broker is not None:
            try:
                script = diagnose_command(str(m.inventory.get("shell") or "sh"))
                d = await asyncio.wait_for(asyncio.wrap_future(self._broker.submit(m.id, script, 60)), 120)
                why = diagnosis(d.output) if d.exit == 0 else (d.error or d.output or why)[-200:]
                if r.exit not in (0, None) and "no obvious cause" in why:      # what the install itself said
                    why = (r.output or r.error or why).strip()[-300:]
            except asyncio.TimeoutError:
                pass
        log.warning("ssh to %s through the hub fails: %s; ssh said: %s", name, why, said)
        await self.tell_owner(f"{name}: ssh through the hub does not work yet: {why}. ssh said: {said}\n"
                              f"Commands still work (.run, the dashboard, 1cmd exec on the hub), "
                              f"so a session on the hub can fix this itself. "
                              f"When it is fixed, .exec {name} on checks again.")

    async def on_machine_joined(self, machine: Machine) -> None:
        if machine.approved:
            self.install_fleet_key(machine.name)
        chat_id = self._store.get(CHAT_KEY)
        if not machine.approved:
            if chat_id and self._connector is not None:
                await self._connector.send_message(
                    chat_id,
                    f"{html.escape(machine.name)} asks to join"
                    f" (from {html.escape(machine.origin or 'unknown address')}).\n"
                    f"{html.escape(summarize(machine.inventory))}\n"
                    "The name and hardware are what the machine says about itself. "
                    "Approve only if you just ran the invite line there.\n"
                    f".approve {machine.name}  /  .deny {machine.name}",
                    buttons=[("Approve", f"ok:{machine.name}"), ("Deny", f"no:{machine.name}")])
            return
        self._was_online[machine.name] = True
        if chat_id and self._connector is not None:
            await self._say(self._connector, chat_id,
                            (f"{machine.name} joined again (same machine, same entry)."
                             if machine.rejoined else f"{machine.name} joined.")
                            + f"\n{summarize(machine.inventory)}")

    def machine_notices(self) -> list[str]:
        """Messages for machines that went offline or came back since last call."""
        if self._registry is None:
            return []
        now = self._registry._clock()
        out: list[str] = []
        for m in self._registry.list():
            online = now - m.last_seen <= OFFLINE_AFTER
            before = self._was_online.get(m.name)
            self._was_online[m.name] = online
            if before is None or before == online:
                continue
            out.append(f"{m.name} is back online." if online else
                       f"{m.name} went offline (no check-in for {_fmt_duration(now - m.last_seen)}).")
        out += self.machine_disk_notices()
        out += self.machine_risk_notices()
        return out

    def machine_risk_notices(self) -> list[str]:
        """Once per machine and risk: what its agent says can go wrong there, and the way out."""
        from onecmd.hub.web import risk_text
        out: list[str] = []
        for m in self._registry.list():
            risks = sorted(r for r in (m.inventory or {}).get("risks") or [] if isinstance(r, str))[:8]
            key = f"risks_told.{m.id}"
            if ",".join(risks) == (self._store.get(key) or ""):
                continue
            new = [r for r in risks if r not in (self._store.get(key) or "").split(",")]
            self._store.set(key, ",".join(risks))
            out += [f"{m.name}: {risk_text(r)}." for r in new]
        return out

    def machine_disk_notices(self) -> list[str]:
        """Once when a machine's disk passes 90% full; again only after it drops below 85%."""
        out: list[str] = []
        for m in self._registry.list():
            mt = m.metrics or {}
            used, total = mt.get("disk_used_gb"), mt.get("disk_total_gb")
            if not isinstance(used, (int, float)) or not isinstance(total, (int, float)) or total <= 0:
                continue
            frac = used / total
            key = f"disk_warned.{m.id}"
            warned = self._store.get(key) == "1"
            if frac >= DISK_FULL and not warned:
                self._store.set(key, "1")
                out.append(f"{m.name}: disk {frac:.0%} full ({total - used:.0f} GB free of {total:.0f} GB).")
            elif frac < DISK_REARM and warned:
                self._store.set(key, "0")
        return out

    async def _set_mode(self, connector: Any, chat_id: str, rest: str) -> None:
        from onecmd.hub.config import PERMISSION_MODES
        name, _, mode = rest.partition(" ")
        mode = mode.strip()
        if not name or not mode:
            await self._say(connector, chat_id,
                            "Usage: .mode <session> <mode>   modes: " + ", ".join(sorted(PERMISSION_MODES)))
            return
        match = {m.lower(): m for m in PERMISSION_MODES}.get(mode.lower())
        if match is None:
            await self._say(connector, chat_id, f"Unknown mode {mode!r}. Modes: " + ", ".join(sorted(PERMISSION_MODES)))
            return
        stored = list(config_mod.stored_sessions(self._store))
        if name not in [s.name for s in stored]:
            await self._say(connector, chat_id, self._unknown(name) if name not in self._sup.names()
                            else f"{name} comes from hub.toml; set permission_mode there.")
            return
        new = [SessionSpec(name=s.name, dir=s.dir, permission_mode=match, trust=s.trust)
               if s.name == name else s for s in stored]
        config_mod.save_sessions(self._store, new)
        self._sup.update(next(s for s in new if s.name == name))
        ok = await asyncio.to_thread(self._sup.restart, name)
        note = (" Claude will not ask before running commands or editing files in it."
                if match == "bypassPermissions" else "")
        await self._say(connector, chat_id,
                        f"{name}: permission mode {match}; restarted{'' if ok else ' (failed, see .screen ' + name + ')'}."
                        + note + " Open a new conversation in the Claude app for it to apply.")

    async def _add(self, connector: Any, chat_id: str, rest: str) -> None:
        name, _, folder = rest.partition(" ")
        if not name or not folder.strip():
            await self._say(connector, chat_id, "Usage: .add <name> <folder>   e.g. .add face ~/apps/face")
            return
        if not tmuxctl.valid_name(name) or name == "login":
            await self._say(connector, chat_id, "Name: lowercase letters, digits, - and _ (max 32).")
            return
        if name in self._sup.names():
            await self._say(connector, chat_id, f"There is already a session named {name}.")
            return
        try:
            path = await asyncio.to_thread(config_mod.resolve_session_dir, folder)
        except (ConfigError, OSError) as exc:
            await self._say(connector, chat_id, f"Cannot use that folder: {exc}")
            return
        # You named the folder yourself, so answer Claude's trust question for it.
        spec = SessionSpec(name=name, dir=path, trust=True)
        from onecmd.hub.fleetkey import write_session_guide
        await asyncio.to_thread(write_session_guide, path)
        self._sup.add(spec)
        config_mod.save_sessions(self._store, [*config_mod.stored_sessions(self._store), spec])
        await asyncio.to_thread(self._sup.tick)
        await self._say(connector, chat_id,
                        f"Starting {name} in {html.escape(path)}.\n"
                        "Claude asks once whether you trust a new folder; I will pass that on here. "
                        f"After that, look for \"{name}\" under Code in the Claude app.")

    def _target(self, name: str) -> str | None:
        if name == "login":
            return login_mod.SESSION
        if name in self._sup.names():
            return tmux_name(name)
        return None

    def _unknown(self, name: str) -> str:
        return f"Unknown session {name!r}. Sessions: " + (", ".join(self._sup.names()) or "none")

    # -- login --------------------------------------------------------------

    async def _login_start(self, connector: Any, chat_id: str) -> None:
        try:
            url = await asyncio.to_thread(self._relay.start)
        except LoginError as exc:
            await self._say(connector, chat_id, f"Could not start login: {exc}")
            return
        await self._say(
            connector, chat_id,
            "1. Open this link and sign in:\n"
            f"{html.escape(url)}\n\n"
            "2. Copy the code it shows and send it here as your next message.\n"
            "3. Wait: checking the code takes up to a minute. I will reply \"Signed in.\"\n"
            "Send .cancel to abandon.")

    async def _login_code(self, connector: Any, chat_id: str, code: str, raw: Any) -> None:
        # The code is single-use, but do not leave it in the chat.
        mid = getattr(getattr(raw, "effective_message", None), "message_id", None)
        if mid is not None:
            try:
                await connector.delete_message(chat_id, str(mid))
            except Exception:
                pass
        await self._say(connector, chat_id,
                        "Got the code (deleted from the chat). Checking it with Claude, "
                        "this can take up to a minute. Please wait for \"Signed in.\"")
        result = await asyncio.to_thread(self._relay.submit, code)
        if not result.ok:
            await self._say(connector, chat_id, result.message)
            return
        self._store.delete(LOGGED_OUT_KEY)
        status = await asyncio.to_thread(claude_cli.auth_status, self._claude)
        restarted = []
        for name in self._sup.names():
            if await asyncio.to_thread(self._sup.restart, name):
                restarted.append(name)
        msg = "Signed in. " + format_auth(status)
        if restarted:
            msg += "\nRestarted: " + ", ".join(restarted)
        await self._say(connector, chat_id, msg)

    # -- monitor ------------------------------------------------------------

    def auth_notice(self, status: claude_cli.AuthStatus,
                    now: datetime | None = None) -> str | None:
        """Decide whether the login state deserves a (non-repeated) message."""
        if not status.ok:
            return None
        if not status.remote_control_capable:
            if self._store.get(LOGGED_OUT_KEY):
                return None
            self._store.set(LOGGED_OUT_KEY, "1")
            return "Claude is signed out on the hub; Remote Control is down. Send .login"
        self._store.delete(LOGGED_OUT_KEY)
        left = status.hours_left(now)
        if left is None or left > WARN_HOURS or status.expires_at is None:
            return None
        stamp = status.expires_at.isoformat()
        if self._store.get(WARNED_KEY) == stamp:
            return None
        self._store.set(WARNED_KEY, stamp)
        if left <= 0:
            return "Claude login on the hub has expired. Send .login"
        return (f"Claude login on the hub expires in {_fmt_duration(left * 3600)}. "
                "Send .login to renew it now.")

    def disk_notices(self) -> list[str]:
        from onecmd.hub import diskguard
        try:
            rep = diskguard.clean(claude_bin=self._claude)
        except Exception:
            log.exception("disk cleanup failed")
            return []
        if rep.removed:
            log.info("disk cleanup freed %d bytes (%d items); %.0f%% -> %.0f%%",
                     rep.freed, len(rep.removed), rep.before * 100, rep.after * 100)
        msg = diskguard.notice(rep)
        return [msg] if msg else []

    async def monitor(self, connector: Any) -> None:
        self.bind(connector)
        last_auth = 0.0
        last_disk = 0.0
        loop = asyncio.get_running_loop()
        while True:
            try:
                events = await asyncio.to_thread(self._sup.tick)
                events += self.machine_notices()
                if loop.time() - last_disk >= DISK_INTERVAL or last_disk == 0.0:
                    last_disk = loop.time()
                    events += await asyncio.to_thread(self.disk_notices)
                if loop.time() - last_auth >= AUTH_INTERVAL or last_auth == 0.0:
                    last_auth = loop.time()
                    status = await asyncio.to_thread(claude_cli.auth_status, self._claude)
                    notice = self.auth_notice(status, datetime.now(timezone.utc))
                    if notice:
                        events.append(notice)
                chat_id = self._store.get(CHAT_KEY)
                if chat_id:
                    for event in events:
                        buttons = getattr(event, "buttons", None)
                        if buttons:
                            try:
                                await connector.send_message(chat_id, html.escape(str(event)),
                                                             buttons=buttons)
                                continue
                            except Exception as exc:
                                log.error("send failed: %s", exc)
                        await self._say(connector, chat_id, event)
                elif events:
                    log.warning("no owner chat yet; dropped: %s", events)
            except asyncio.CancelledError:
                raise
            except Exception:
                log.exception("monitor tick failed")
            await asyncio.sleep(RC_INTERVAL)

    async def _say(self, connector: Any, chat_id: str, text: str) -> None:
        try:
            await connector.send_message(chat_id, text)
        except Exception as exc:
            log.error("send failed: %s", exc)
