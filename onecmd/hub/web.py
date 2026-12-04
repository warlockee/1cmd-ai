"""Hub HTTP API for machines.  Put TLS in front of it (see docs/hub.md).

  GET  /j/{token}      shell script that enrols the machine running it
                       (token: one-time from .join, or the standing invite key)
  GET  /agent.py       the agent (no secrets in it)
  POST /api/join       {token, inventory} -> {id, secret, name}
  POST /api/heartbeat  Bearer id.secret; {inventory?, metrics?} -> {interval, agent_sha256}
  POST /api/poll       Bearer; held open up to 25 s -> {job: {id, cmd, timeout} | null}
  POST /api/result     Bearer; {id, exit, output, seconds}
  GET  /update.sh      replaces the agent on an already-joined machine (keeps its identity)
  GET  /dash           resource dashboard (owner only; sign in with the link from .dash)
"""
from __future__ import annotations

import logging

import json
import re
import shlex
from pathlib import Path
from typing import Any, Awaitable, Callable

from fastapi import FastAPI, Header, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, StreamingResponse

import asyncio

from onecmd.hub import dashpage
from onecmd.hub.jobs import Broker
from onecmd.hub.tunnel import CHUNK, Tunnels
from onecmd.hub.machines import (DASH_SESSION_TTL, HEARTBEAT_INTERVAL, GuessLimiter, Machine,
                                 Registry)

log = logging.getLogger(__name__)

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

UPDATE_SCRIPT = r'''#!/bin/sh
# 1cmd: replace the agent on a machine that has already joined.  Identity is kept.
set -eu
HUB=__HUB__
DIR="$HOME/.1cmd"
[ -f "$DIR/agent.json" ] || { echo "1cmd: this machine has not joined (no $DIR/agent.json)" >&2; exit 1; }
curl -fsSL "$HUB/agent.py" -o "$DIR/agent.py.new"
python3 -c 'import sys; compile(open(sys.argv[1]).read(), "agent.py", "exec")' "$DIR/agent.py.new"
mv "$DIR/agent.py.new" "$DIR/agent.py"
PY="$(command -v python3)"
if command -v systemctl >/dev/null 2>&1 && systemctl --user cat onecmd-agent >/dev/null 2>&1; then
  systemctl --user restart onecmd-agent
elif [ "$(id -u)" = 0 ] && command -v systemctl >/dev/null 2>&1 && systemctl cat onecmd-agent >/dev/null 2>&1; then
  systemctl restart onecmd-agent
else
  pkill -f "$DIR/agent.py run" 2>/dev/null || true
  nohup "$PY" "$DIR/agent.py" run >"$DIR/agent.log" 2>&1 &
  if command -v crontab >/dev/null 2>&1 && ! crontab -l 2>/dev/null | grep -q "1cmd/agent.py run"; then
    { crontab -l 2>/dev/null; echo "@reboot $PY $DIR/agent.py run >$DIR/agent.log 2>&1"; } | crontab - \
      && echo "1cmd: added a crontab @reboot entry so the agent starts after a reboot"
  fi
fi
echo "1cmd: agent updated. From now on it updates itself."
'''

COOKIE = "onecmd_dash"
_NO_STORE = {"Cache-Control": "no-store", "X-Frame-Options": "DENY",
             "Referrer-Policy": "no-referrer", "X-Content-Type-Options": "nosniff",
             "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; "
                                        "script-src 'unsafe-inline'; connect-src 'self'; "
                                        "form-action 'self'; frame-ancestors 'none'"}

EXPIRED_SCRIPT = ("#!/bin/sh\necho '1cmd: this join link has expired or was already used. "
                  "Ask the hub owner for a new one.' >&2\nexit 1\n")


def join_script(public_url: str, token: str) -> str:
    return (JOIN_SCRIPT.replace("__HUB__", shlex.quote(public_url.rstrip("/")))
            .replace("__TOKEN__", shlex.quote(token)))


def current_agent_sha() -> str:
    import hashlib
    return hashlib.sha256(AGENT_FILE.read_bytes()).hexdigest()


POLL_HOLD = 25.0       # seconds a poll stays open; keep under the proxy's read timeout


def create_app(registry: Registry, public_url: str,
               on_joined: JoinedFn | None = None, broker: Broker | None = None,
               poll_hold: float = POLL_HOLD, tunnels: Tunnels | None = None,
               proxy_host: str | None = None, proxy_port: int = 0) -> FastAPI:
    want_proxy = tunnels is not None and proxy_host and proxy_port
    lifespan = None
    if want_proxy:
        from contextlib import asynccontextmanager

        from onecmd.hub.proxy import start_proxy_server

        @asynccontextmanager
        async def lifespan(_app):
            srv = await start_proxy_server(proxy_host, proxy_port, registry, tunnels)
            try:
                yield
            finally:
                srv.close()

    app = FastAPI(title="1cmd hub", docs_url=None, redoc_url=None, openapi_url=None,
                  lifespan=lifespan)
    guesses = GuessLimiter(registry._clock)

    agent_sha = current_agent_sha()
    base = public_url.rstrip("/")
    secure = base.startswith("https://")
    update_cmd = f"curl -fsSL {base}/update.sh | sh"

    def _signed_in(request: Request) -> bool:
        return registry.dash_session_valid(request.cookies.get(COOKIE, ""))

    def _denied(msg: str, status: int) -> HTMLResponse:
        return HTMLResponse(dashpage.DENIED_PAGE.replace("__MSG__", msg), status_code=status,
                            headers=_NO_STORE)

    @app.get("/update.sh", response_class=PlainTextResponse)
    async def update_script() -> str:
        return UPDATE_SCRIPT.replace("__HUB__", shlex.quote(base))

    @app.get("/dash/login/{token}")
    async def dash_login_page(token: str) -> HTMLResponse:
        # A GET never signs in: link previewers fetch URLs, and the token works once.
        if not registry.dash_token_valid(token):
            return _denied("This sign-in link has expired or was already used.", 403)
        return HTMLResponse(dashpage.LOGIN_PAGE, headers=_NO_STORE)

    @app.post("/dash/login/{token}")
    async def dash_login(token: str):
        sid = registry.redeem_dash_token(token)
        if sid is None:
            return _denied("This sign-in link has expired or was already used.", 403)
        resp = RedirectResponse("/dash", status_code=303, headers=_NO_STORE)
        resp.set_cookie(COOKIE, sid, max_age=DASH_SESSION_TTL, httponly=True, secure=secure,
                        samesite="lax", path="/dash")
        return resp

    @app.get("/dash")
    async def dash(request: Request) -> HTMLResponse:
        if not _signed_in(request):
            return _denied("You are not signed in.", 401)
        return HTMLResponse(dashpage.DASH_PAGE, headers=_NO_STORE)

    @app.get("/dash/data")
    async def dash_data(request: Request):
        from fastapi.responses import JSONResponse
        if not _signed_in(request):
            return JSONResponse({"detail": "signed out"}, status_code=401, headers=_NO_STORE)
        now = registry._clock()
        machines = [{"name": m.name, "online": m.online(now),
                     "last_seen_ago": max(0, round(now - m.last_seen)),
                     "inventory": {k: m.inventory.get(k) for k in ("gpus", "cpus", "mem_mb", "os", "docker")},
                     "labels": list(m.labels), "metrics": m.metrics, "exec_ok": m.exec_ok,
                     "agent_current": bool(m.metrics) and m.metrics.get("agent_sha") == agent_sha[:12]}
                    for m in registry.list()]
        return JSONResponse({"machines": machines, "pending": len(registry.list(pending=True)),
                             "update_cmd": update_cmd}, headers=_NO_STORE)

    @app.post("/dash/labels")
    async def dash_labels(request: Request):
        """Add or remove a machine's labels from the dashboard.

        Signed-in browser only. Requiring a JSON body and a custom header means a
        page on another site cannot make the browser send this (that would need a
        CORS preflight, which the hub never allows); the session cookie is also
        SameSite=Lax, and a foreign Origin is refused outright.
        """
        from fastapi.responses import JSONResponse
        if not _signed_in(request):
            return JSONResponse({"error": "Signed out. Send .dash to your bot."}, status_code=401)
        origin = request.headers.get("origin")
        if (request.headers.get("x-1cmd") != "1"
                or not request.headers.get("content-type", "").startswith("application/json")
                or (origin and origin.rstrip("/") != base)):
            return JSONResponse({"error": "refused"}, status_code=403)
        data = await _json(request)
        name, add, remove = data.get("name"), data.get("add") or [], data.get("remove") or []
        if (not isinstance(name, str) or not isinstance(add, list) or not isinstance(remove, list)
                or not all(isinstance(x, str) for x in add + remove) or len(add) + len(remove) > 16):
            return JSONResponse({"error": "bad request"}, status_code=400)
        result = registry.label(name, [a.strip() for a in add if a.strip()], remove)
        if isinstance(result, str):
            return JSONResponse({"error": result}, status_code=400)
        log.info("dashboard: labels of %s are now %s", name, list(result))
        return JSONResponse({"labels": list(result)}, headers=_NO_STORE)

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
        previous = data.get("previous")
        result = registry.join(token, inv, origin=origin,
                               previous=previous if isinstance(previous, str) else None)
        if result is None:
            guesses.failed(origin)
            raise HTTPException(403, "join link expired or already used")
        if result == "full":
            raise HTTPException(429, "too many join requests are waiting for an answer")
        machine, secret = result
        if on_joined:
            await on_joined(machine)
        return {"id": machine.id, "secret": secret, "name": machine.name, "rejoined": machine.rejoined,
                "pending": not machine.approved, "interval": HEARTBEAT_INTERVAL}

    def _machine(authorization: str) -> str:
        scheme, _, cred = authorization.partition(" ")
        mid = registry.authenticate(cred) if scheme.lower() == "bearer" else None
        if mid is None:
            raise HTTPException(401, "unknown machine")
        return mid

    @app.post("/api/poll")
    async def poll(authorization: str = Header(default="")) -> dict[str, Any]:
        mid = _machine(authorization)
        if broker is None:
            raise HTTPException(404, "remote commands are not enabled on this hub")
        deadline = asyncio.get_running_loop().time() + poll_hold
        while True:
            # Checked on every pass: turning a machine off stops jobs already queued for it.
            allowed = registry.may_exec(mid)
            job = broker.take(mid) if allowed else None
            tun = broker.take_tunnel(mid) if allowed else None
            if job is not None or tun is not None or asyncio.get_running_loop().time() >= deadline:
                out: dict[str, Any] = {"job": job}
                if tun is not None:
                    out["tunnel"] = tun
                return out
            await asyncio.sleep(0.2)

    @app.post("/api/result")
    async def result(request: Request, authorization: str = Header(default="")) -> dict[str, Any]:
        mid = _machine(authorization)
        raw = await request.body()
        if len(raw) > 256 * 1024:
            raise HTTPException(413, "body too large")
        try:
            data = json.loads(raw)
        except ValueError:
            raise HTTPException(400, "invalid JSON") from None
        if broker is None or not isinstance(data, dict):
            raise HTTPException(400, "invalid result")
        ok = broker.finish(mid, str(data.get("id", "")), data.get("exit"), data.get("output"),
                           data.get("seconds"))
        return {"ok": ok}

    @app.get("/api/tunnel/{tid}/down")
    async def tunnel_down(tid: str, authorization: str = Header(default="")):
        mid = _machine(authorization)
        tun = tunnels.get(tid, mid) if tunnels else None
        if tun is None:
            raise HTTPException(404, "no such tunnel")
        tun.down_attached.set()

        async def gen():
            try:
                while True:
                    chunk = await tun.to_machine.get()
                    if chunk is None:
                        return
                    yield chunk
            finally:
                tun.close()
        return StreamingResponse(gen(), media_type="application/octet-stream")

    @app.post("/api/tunnel/{tid}/up")
    async def tunnel_up(request: Request, tid: str, authorization: str = Header(default="")):
        mid = _machine(authorization)
        tun = tunnels.get(tid, mid) if tunnels else None
        if tun is None:
            raise HTTPException(404, "no such tunnel")
        tun.up_attached.set()
        try:
            async for chunk in request.stream():
                if chunk:
                    tun.to_hub.put_nowait(chunk)
        finally:
            tun.close()
        return {"ok": True}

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
        met = data.get("metrics")
        registry.heartbeat(mid, inv if (approved and isinstance(inv, dict)) else None,
                           met if (approved and isinstance(met, dict)) else None)
        return {"ok": True, "pending": not approved, "interval": HEARTBEAT_INTERVAL,
                "agent_sha256": agent_sha}

    return app
