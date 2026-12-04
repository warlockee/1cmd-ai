"""Thin wrapper over the official ``claude`` CLI.

The hub never reads, copies or refreshes Claude credentials itself.  It only
asks the CLI: ``claude auth status`` here, ``claude auth login`` in login.py.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
from dataclasses import dataclass
from datetime import datetime, timezone

# If either is set, Claude Code uses it instead of the claude.ai login, and
# Remote Control refuses to start.
SHADOWING_ENV: tuple[str, ...] = ("CLAUDE_CODE_OAUTH_TOKEN", "ANTHROPIC_API_KEY")


@dataclass(frozen=True)
class AuthStatus:
    ok: bool                       # the CLI answered and we parsed it
    logged_in: bool = False
    method: str = ""               # "claude.ai" is what Remote Control needs
    email: str = ""
    expires_at: datetime | None = None
    error: str = ""

    @property
    def remote_control_capable(self) -> bool:
        return self.logged_in and self.method == "claude.ai"

    def hours_left(self, now: datetime | None = None) -> float | None:
        if self.expires_at is None:
            return None
        now = now or datetime.now(timezone.utc)
        return (self.expires_at - now).total_seconds() / 3600


def find_claude(configured: str | None = None) -> str | None:
    if configured:
        path = os.path.expanduser(configured)
        return path if os.access(path, os.X_OK) else None
    return shutil.which("claude")


def clean_env() -> dict[str, str]:
    return {k: v for k, v in os.environ.items() if k not in SHADOWING_ENV}


def parse_auth_status(text: str) -> AuthStatus:
    try:
        data = json.loads(text)
    except (ValueError, TypeError):
        return AuthStatus(ok=False, error="unexpected output from `claude auth status`")
    if not isinstance(data, dict):
        return AuthStatus(ok=False, error="unexpected output from `claude auth status`")
    expires: datetime | None = None
    raw = data.get("loginExpiresAt")
    if isinstance(raw, str):
        try:
            expires = datetime.fromisoformat(raw.replace("Z", "+00:00"))
            if expires.tzinfo is None:
                expires = expires.replace(tzinfo=timezone.utc)
        except ValueError:
            expires = None
    return AuthStatus(
        ok=True,
        logged_in=bool(data.get("loggedIn")),
        method=str(data.get("authMethod") or ""),
        email=str(data.get("email") or ""),
        expires_at=expires,
    )


def auth_status(claude_bin: str) -> AuthStatus:
    try:
        proc = subprocess.run([claude_bin, "auth", "status"], capture_output=True,
                              text=True, timeout=30, env=clean_env())
    except (subprocess.TimeoutExpired, OSError) as exc:
        return AuthStatus(ok=False, error=f"could not run claude: {exc}")
    # Logged-out status exits non-zero but still prints JSON.
    status = parse_auth_status(proc.stdout)
    if not status.ok and proc.stderr.strip():
        return AuthStatus(ok=False, error=proc.stderr.strip()[:300])
    return status
