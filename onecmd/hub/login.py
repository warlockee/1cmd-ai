"""Relay the ``claude auth login`` browser flow through chat.

  start()        run `claude auth login` in a tmux session, return the sign-in URL
  submit(code)   type the code the user got from the browser, report the outcome
  cancel()

Depends on two things the CLI prints: an https URL, and the line that asks for
the code.  If a Claude Code update changes them, start() fails with the raw
screen so the user can still act on it.
"""
from __future__ import annotations

import re
import time
from dataclasses import dataclass
from typing import Callable

from onecmd.hub import claude_cli, tmuxctl

SESSION = "login"
_URL_RE = re.compile(r"https://[^\s<>\"']+")
_PROMPT_RE = re.compile(r"paste code", re.IGNORECASE)
_CODE_RE = re.compile(r"^[\x21-\x7e]{8,2048}$")   # printable, no spaces


class LoginError(RuntimeError):
    pass


@dataclass(frozen=True)
class LoginResult:
    ok: bool
    message: str


def find_login_url(screen: str) -> str | None:
    for url in _URL_RE.findall(screen):
        if "oauth" in url or "claude.ai" in url or "anthropic.com" in url:
            return url.rstrip(".,)")
    return None


def last_error_line(screen: str) -> str:
    """The CLI's complaint: the last non-prompt, non-URL line on screen."""
    for line in reversed([l.strip() for l in screen.splitlines() if l.strip()]):
        if _PROMPT_RE.search(line) or _URL_RE.search(line):
            continue
        return line[:300]
    return ""


class LoginRelay:
    def __init__(self, claude_bin: str, *, sleep: Callable[[float], None] = time.sleep,
                 url_timeout: float = 30.0, result_timeout: float = 60.0) -> None:
        self._claude = claude_bin
        self._sleep = sleep
        self._url_timeout = url_timeout
        self._result_timeout = result_timeout
        self.awaiting_code = False

    def start(self) -> str:
        self.awaiting_code = False
        if not tmuxctl.start(SESSION, [self._claude, "auth", "login"],
                             unset_env=claude_cli.SHADOWING_ENV):
            raise LoginError("could not start a tmux session (is tmux installed?)")
        waited = 0.0
        screen = ""
        while waited < self._url_timeout:
            self._sleep(1.0)
            waited += 1.0
            screen = tmuxctl.capture(SESSION)
            url = find_login_url(screen)
            if url:
                self.awaiting_code = True
                return url
            st = tmuxctl.state(SESSION)
            if st is None or st.dead:
                break
        tmuxctl.kill(SESSION)
        raise LoginError("no sign-in link appeared. Screen was:\n" + (screen[-800:] or "(empty)"))

    def submit(self, code: str) -> LoginResult:
        code = code.strip()
        if not self.awaiting_code:
            return LoginResult(False, "No login in progress. Send .login first.")
        if not _CODE_RE.match(code):
            return LoginResult(False, "That does not look like a code (no spaces, copy all of it).")
        st = tmuxctl.state(SESSION)
        if st is None or st.dead:
            self.awaiting_code = False
            return LoginResult(False, "The login process is gone. Send .login to start again.")
        before = tmuxctl.capture(SESSION)
        prompts_before = len(_PROMPT_RE.findall(before))
        tmuxctl.send_text(SESSION, code)
        self._sleep(0.5)
        tmuxctl.send_enter(SESSION)

        waited = 0.0
        while waited < self._result_timeout:
            self._sleep(1.0)
            waited += 1.0
            st = tmuxctl.state(SESSION)
            screen = tmuxctl.capture(SESSION)
            if st is None or st.dead:
                self.awaiting_code = False
                status = claude_cli.auth_status(self._claude)
                tmuxctl.kill(SESSION)
                if status.remote_control_capable:
                    return LoginResult(True, "Signed in.")
                detail = last_error_line(screen) or status.error or "not signed in"
                return LoginResult(False, f"Login did not complete: {detail}")
            if len(_PROMPT_RE.findall(screen)) > prompts_before:
                # The CLI rejected the code and is asking again.
                return LoginResult(False, last_error_line(screen) or "Code rejected. Send it again.")
        return LoginResult(False, "Timed out waiting for the login to finish. "
                                  "Send .screen login to see where it is.")

    def cancel(self) -> None:
        self.awaiting_code = False
        tmuxctl.kill(SESSION)
