"""Hub HTTP API for machines.  Put TLS in front of it (see docs/hub.md).

  GET  /j/{token}      shell script that enrols the machine running it
                       (token: one-time from .join, or the standing invite key)
  GET  /agent.py       the agent (no secrets in it)
  POST /api/join       {token, inventory} -> {id, secret, name}
  POST /api/heartbeat  Bearer id.secret; {inventory?} -> {interval}
"""
from __future__ import annotations

import re
import shlex
from pathlib import Path
from typing import Any, Awaitable, Callable

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import PlainTextResponse

from onecmd.hub.machines import HEARTBEAT_INTERVAL, GuessLimiter, Machine, Registry

AGENT_FILE = Path(__file__).parent.parent / "agent" / "agent.py"
MAX_BODY = 64 * 1024
_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{5,64}$")

def _origin(request: Request) -> str:
    """Address of the machine asking.  Behind the local TLS proxy, what the proxy saw."""
    host = request.client.host if request.client else ""
    if host in ("127.0.0.1", "::1"):
        fwd = request.headers.get("x-forwarded-for", "")
        if fwd:
            return fwd.split(",")[-1].strip()
    return host


JoinedFn = Callable[[Machine], Awaitable[None]]

JOIN_SCRIPT = r'''#!/bin/sh
# 1cmd: enrol this machine.  Generated for one use; the token expires.
set -eu
HUB=__HUB__
TOKEN=__TOKEN__
DIR="$HOME/.1cmd"

command -v python3 >/dev/null 2>&1 && python3 -c 'import sys; sys.exit(sys.version_info < (3, 8))' \
  || { echo "1cmd: python3 (3.8 or newer) is required on this machine" >&2; exit 1; }

umask 077
mkdir -p "$DIR"
curl -fsSL "$HUB/agent.py" -o "$DIR/agent.py"
python3 "$DIR/agent.py" join "$HUB" "$TOKEN"
[ "${ONECMD_NO_SERVICE:-}" = 1 ] && exit 0

PY="$(command -v python3)"
UNIT="[Unit]
Description=1cmd machine agent
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=$PY $DIR/agent.py run
Restart=on-failure
RestartSec=10

[Install]
"
if [ "$(id -u)" = 0 ] && command -v systemctl >/dev/null 2>&1; then
  printf '%sWantedBy=multi-user.target\n' "$UNIT" > /etc/systemd/system/onecmd-agent.service
  systemctl daemon-reload
  systemctl enable --quiet onecmd-agent
  systemctl restart onecmd-agent
elif command -v systemctl >/dev/null 2>&1 && systemctl --user show-environment >/dev/null 2>&1; then
  mkdir -p "$HOME/.config/systemd/user"
  printf '%sWantedBy=default.target\n' "$UNIT" > "$HOME/.config/systemd/user/onecmd-agent.service"
  systemctl --user daemon-reload
  systemctl --user enable --quiet onecmd-agent
  systemctl --user restart onecmd-agent
  loginctl enable-linger "$(id -un)" 2>/dev/null \
    || echo "1cmd: run 'sudo loginctl enable-linger $(id -un)' so the agent survives logout"
else
  nohup "$PY" "$DIR/agent.py" run >"$DIR/agent.log" 2>&1 &
  echo "1cmd: no systemd here; agent started in the background (will not survive a reboot)"
fi
echo "1cmd: done. This machine now reports to the hub."
'''

BLOCKED_SCRIPT = ("#!/bin/sh\necho '1cmd: too many wrong join codes from here. "
                  "Wait 15 minutes and try again.' >&2\nexit 1\n")

EXPIRED_SCRIPT = ("#!/bin/sh\necho '1cmd: this join link has expired or was already used. "
                  "Ask the hub owner for a new one.' >&2\nexit 1\n")


def join_script(public_url: str, token: str) -> str:
    return (JOIN_SCRIPT.replace("__HUB__", shlex.quote(public_url.rstrip("/")))
            .replace("__TOKEN__", shlex.quote(token)))


def create_app(registry: Registry, public_url: str,
               on_joined: JoinedFn | None = None) -> FastAPI:
    app = FastAPI(title="1cmd hub", docs_url=None, redoc_url=None, openapi_url=None)
    guesses = GuessLimiter(registry._clock)

    async def _json(request: Request) -> dict[str, Any]:
        raw = await request.body()
        if len(raw) > MAX_BODY:
            raise HTTPException(413, "body too large")
        try:
            data = await request.json()
        except Exception:
            raise HTTPException(400, "invalid JSON") from None
        if not isinstance(data, dict):
            raise HTTPException(400, "invalid JSON")
        return data

    @app.get("/j/{token}", response_class=PlainTextResponse)
    async def join_link(token: str, request: Request) -> str:
        origin = _origin(request)
        if guesses.blocked(origin):
            return BLOCKED_SCRIPT
        if not _TOKEN_RE.match(token) or not registry.link_valid(token):
            guesses.failed(origin)
            return EXPIRED_SCRIPT
        return join_script(public_url, token)

    @app.get("/agent.py", response_class=PlainTextResponse)
    async def agent_file() -> str:
        return AGENT_FILE.read_text()

    @app.post("/api/join")
    async def join(request: Request) -> dict[str, Any]:
        data = await _json(request)
        token, inv = data.get("token"), data.get("inventory")
        if not isinstance(token, str) or not isinstance(inv, dict):
            raise HTTPException(400, "token and inventory are required")
        origin = _origin(request)
        if guesses.blocked(origin):
            raise HTTPException(429, "too many wrong join codes; wait 15 minutes")
        result = registry.join(token, inv, origin=origin)
        if result is None:
            guesses.failed(origin)
            raise HTTPException(403, "join link expired or already used")
        if result == "full":
            raise HTTPException(429, "too many join requests are waiting for an answer")
        machine, secret = result
        if on_joined:
            await on_joined(machine)
        return {"id": machine.id, "secret": secret, "name": machine.name,
                "pending": not machine.approved, "interval": HEARTBEAT_INTERVAL}

    @app.post("/api/heartbeat")
    async def heartbeat(request: Request, authorization: str = Header(default="")) -> dict[str, Any]:
        scheme, _, cred = authorization.partition(" ")
        mid = registry.authenticate(cred) if scheme.lower() == "bearer" else None
        if mid is None:
            raise HTTPException(401, "unknown machine")
        data = await _json(request)
        inv = data.get("inventory")
        approved = registry.is_approved(mid)
        # A pending machine may only say it is alive: what it reported when it
        # asked to join is what the owner is deciding on.
        registry.heartbeat(mid, inv if (approved and isinstance(inv, dict)) else None)
        return {"ok": True, "pending": not approved, "interval": HEARTBEAT_INTERVAL}

    return app
