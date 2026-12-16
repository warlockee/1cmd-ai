"""Hub HTTP API for machines.  Put TLS in front of it (see docs/hub.md).

  GET  /j/{token}      shell script that enrols the machine running it
                       (a PowerShell one when PowerShell asks: Windows)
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
import secrets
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


def risk_text(code: str) -> str:
    """What an agent's risk code means, in words, with the way out."""
    if code == "no-service":
        return ("the agent is a plain background process: nothing restarts it, and a job that runs out of "
                "memory can take it down. Fix there: `python3 ~/.1cmd/agent.py service` (it says what an "
                "admin has to allow first, if anything)")
    if code.startswith("oomd:"):
        unit = code[5:][:80]
        return (f"systemd-oomd kills whole groups at {unit}: under memory pressure it can end a tmux and "
                f"everything in it at once. Fix there (root): a drop-in for {unit} with "
                "ManagedOOMMemoryPressure=auto and ManagedOOMSwap=auto, then `systemctl daemon-reload`")
    if code == "no-linger":
        return ("the agent is a user service without lingering: it stops when that user's last login ends. "
                "Fix there: `sudo loginctl enable-linger <user>`, or `python3 ~/.1cmd/agent.py root on` "
                "(which also does it)")
    win_fix = ("Fix there, in a PowerShell window (say Yes to the prompt): "
               "`& ~\\.1cmd\\python\\python.exe ~\\.1cmd\\agent.py service`")
    if code == "no-task":
        return "the agent is a plain process: nothing starts it again after a crash or a restart of Windows. " + win_fix
    if code == "login-only":
        return ("the agent starts when its user logs in to Windows, not with the machine, and has no administrator "
                "rights (the hub cannot install software or set up ssh there). " + win_fix)
    if code == "sleeps":
        return ("Windows puts this machine to sleep when it is idle, and it is offline while asleep. "
                "Fix from the hub: `1cmd exec <machine> -- powercfg /change standby-timeout-ac 0`")
    return code[:120]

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

# Admin work from the hub (installing packages, adding users) needs root here.
# Ask once now, instead of every time later; Enter skips it.
if [ "$(id -u)" != 0 ] && [ "${ONECMD_NO_ROOT:-}" != 1 ] && command -v sudo >/dev/null 2>&1 \
   && ! sudo -n true 2>/dev/null && [ -t 1 ] && ( : </dev/tty ) 2>/dev/null; then
  echo "1cmd: to let the hub also do admin tasks here (sudo without a password for $(id -un)):"
  python3 "$DIR/agent.py" root on </dev/tty || true
fi
python3 "$DIR/agent.py" service
echo "1cmd: done. This machine now reports to the hub."
'''

# The same for Windows: what `irm <join link> | iex` runs in PowerShell.
PYTHON_WIN = ("3.12.10", {"amd64": "4acbed6dd1c744b0376e3b1cf57ce906f9dc9e95e68824584c8099a63025a3c3",
                          "arm64": "3065efc3d382d1cda66757ac71ade11904fa6e350f5a97eb74811acd71ba5532",
                          "win32": "084b9eb24cb848605c895d05b738fbc2572efc8b4c18c415a824065864a2b853"})

JOIN_PS = r'''# 1cmd: enrol this Windows machine.  Generated for one use; the token expires.
& {
  $ErrorActionPreference = 'Stop'
  $ProgressPreference = 'SilentlyContinue'
  [Net.ServicePointManager]::SecurityProtocol = [Net.ServicePointManager]::SecurityProtocol -bor [Net.SecurityProtocolType]::Tls12
  $Hub = '__HUB__'
  $Token = '__TOKEN__'
  $Dir = Join-Path $env:USERPROFILE '.1cmd'
  $Py = Join-Path $Dir 'python\python.exe'
  $Agent = Join-Path $Dir 'agent.py'
  New-Item -ItemType Directory -Force -Path $Dir | Out-Null
  if (-not (Test-Path $Py)) {
    # Windows has no Python of its own.  The agent gets a private copy from
    # python.org (11 MB, checked against its checksum): nothing is installed
    # system-wide and a Python you already have is left alone.
    $Cpu = if ($env:PROCESSOR_ARCHITEW6432) { $env:PROCESSOR_ARCHITEW6432 } else { $env:PROCESSOR_ARCHITECTURE }
    $Arch = switch ($Cpu) { 'ARM64' { 'arm64' } 'x86' { 'win32' } default { 'amd64' } }
    $Sums = @{ amd64 = '__SUM_amd64__'; arm64 = '__SUM_arm64__'; win32 = '__SUM_win32__' }
    $Zip = Join-Path $Dir 'python.zip'
    Write-Host '1cmd: getting Python for the agent (11 MB) ...'
    Invoke-WebRequest -UseBasicParsing "https://www.python.org/ftp/python/__PYVER__/python-__PYVER__-embed-$Arch.zip" -OutFile $Zip
    # (.NET itself here: the cmdlets for this are missing in some PowerShell setups)
    $Sum = [BitConverter]::ToString([Security.Cryptography.SHA256]::Create().ComputeHash([IO.File]::ReadAllBytes($Zip))) -replace '-', ''
    if ($Sum -ne $Sums[$Arch]) {
      Remove-Item $Zip
      throw '1cmd: the Python download does not match its checksum; nothing was installed'
    }
    $Tmp = Join-Path $Dir 'python.new'
    if (Test-Path $Tmp) { Remove-Item -Recurse -Force $Tmp }
    Add-Type -AssemblyName System.IO.Compression.FileSystem
    [IO.Compression.ZipFile]::ExtractToDirectory($Zip, $Tmp)
    Remove-Item $Zip
    if (Test-Path (Join-Path $Dir 'python')) { Remove-Item -Recurse -Force (Join-Path $Dir 'python') }
    Rename-Item $Tmp 'python'
  }
  Invoke-WebRequest -UseBasicParsing "$Hub/agent.py" -OutFile $Agent
  $ErrorActionPreference = 'Continue'
  & $Py $Agent join $Hub $Token
  if ($LASTEXITCODE -ne 0) { return }
  if ($env:ONECMD_NO_SERVICE -eq '1') { return }
  # Starts with Windows and may do admin work when you say Yes to the one
  # prompt; otherwise it runs for this user, from their login on.
  & $Py $Agent service
  if ($LASTEXITCODE -eq 0) { Write-Host '1cmd: done. This machine now reports to the hub.' }
}
'''

BLOCKED_PS = "Write-Host '1cmd: too many wrong join codes from here. Wait 15 minutes and try again.' -ForegroundColor Red\n"
EXPIRED_PS = ("Write-Host '1cmd: this join link has expired or was already used. "
              "Ask the hub owner for a new one.' -ForegroundColor Red\n")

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


def join_script_windows(public_url: str, token: str) -> str:
    version, sums = PYTHON_WIN
    text = JOIN_PS.replace("__PYVER__", version)
    for arch, digest in sums.items():
        text = text.replace(f"__SUM_{arch}__", digest)
    return (text.replace("__HUB__", public_url.rstrip("/").replace("'", "''"))
            .replace("__TOKEN__", token.replace("'", "''")))


def wants_powershell(request: Request) -> bool:
    """`irm <link> | iex` on Windows and `curl <link> | sh` elsewhere use the same link."""
    return "powershell" in request.headers.get("user-agent", "").lower()


def windows_line(line: str | None) -> str | None:
    """The PowerShell form of a join line (`curl -fsSL <link> | sh`)."""
    if not line:
        return None
    return "irm " + line.split()[2] + " | iex"


def current_agent_sha() -> str:
    import hashlib
    return hashlib.sha256(AGENT_FILE.read_bytes()).hexdigest()


POLL_HOLD = 25.0       # seconds a poll stays open; keep under the proxy's read timeout


def create_app(registry: Registry, public_url: str,
               on_joined: JoinedFn | None = None, broker: Broker | None = None,
               poll_hold: float = POLL_HOLD, tunnels: Tunnels | None = None,
               proxy_host: str | None = None, proxy_port: int = 0,
               hub: Any | None = None) -> FastAPI:
    want_proxy = tunnels is not None and proxy_host and proxy_port
    lifespan = None
    if want_proxy:
        from contextlib import asynccontextmanager

        from onecmd.hub.proxy import start_proxy_server

        @asynccontextmanager
        async def lifespan(_app):
            srv = await start_proxy_server(proxy_host, proxy_port, registry, tunnels, broker)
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
                     "user": m.inventory.get("user") or "",
                     "root": "root" if m.inventory.get("user") == "root" else (m.inventory.get("root") or ""),
                     "risks": [risk_text(r) for r in m.inventory.get("risks") or [] if isinstance(r, str)][:8],
                     "agent_current": bool(m.metrics) and m.metrics.get("agent_sha") == agent_sha[:12]}
                    for m in registry.list()]
        from onecmd.hub.checks import CHECKS
        from onecmd.hub.machines import summarize
        waiting = [{"name": m.name, "origin": m.origin, "hardware": summarize(m.inventory)}
                   for m in registry.list(pending=True)]
        return JSONResponse({"machines": machines, "pending": len(waiting), "waiting": waiting,
                             "actions": hub is not None and broker is not None,
                             "links": registry.peer_links(),
                             "checks": [[k, v[0]] for k, v in CHECKS.items()],
                             "invite_on": registry.invite_key() is not None,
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
        refused = _guard(request)
        if refused is not None:
            return refused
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

    def _guard(request: Request, need_hub: bool = False):
        """The reply that refuses a dashboard action, or None when it may go ahead."""
        from fastapi.responses import JSONResponse
        if not _signed_in(request):
            return JSONResponse({"error": "Signed out. Send .dash to your bot."}, status_code=401)
        origin = request.headers.get("origin")
        if (request.headers.get("x-1cmd") != "1"
                or not request.headers.get("content-type", "").startswith("application/json")
                or (origin and origin.rstrip("/") != base)):
            return JSONResponse({"error": "refused"}, status_code=403)
        if need_hub and (hub is None or broker is None):
            return JSONResponse({"error": "Actions are not available on this hub."}, status_code=503)
        return None

    runs: dict[str, dict[str, Any]] = {}       # commands started from the dashboard, kept 15 minutes
    run_tasks: set[Any] = set()

    @app.post("/dash/run")
    async def dash_run(request: Request):
        """Start a command (or a fixed check) on named machines; results are read from /dash/run/<id>."""
        import asyncio
        import secrets as _secrets

        from fastapi.responses import JSONResponse

        from onecmd.hub import jobs as jobs_mod
        from onecmd.hub.checks import CHECKS
        refused = _guard(request, need_hub=True)
        if refused is not None:
            return refused
        data = await _json(request)
        names, check, command = data.get("names"), data.get("check"), data.get("command")
        timeout = data.get("timeout", jobs_mod.DEFAULT_TIMEOUT)
        if (not isinstance(names, list) or not names or len(names) > 500
                or not all(isinstance(n, str) for n in names)
                or not isinstance(timeout, int) or not 1 <= timeout <= jobs_mod.MAX_TIMEOUT):
            return JSONResponse({"error": "bad request"}, status_code=400)
        if check is not None:
            if check not in CHECKS:
                return JSONResponse({"error": "unknown check"}, status_code=400)
            command, timeout = CHECKS[check][1], 30
        elif not isinstance(command, str) or not command.strip():
            return JSONResponse({"error": "Type a command."}, status_code=400)
        elif len(command) > jobs_mod.MAX_CMD:
            return JSONResponse({"error": "That command is too long; put it in a script on the machine."},
                                status_code=400)
        wanted = set(names)
        go, skipped = hub.eligible([m for m in registry.list() if m.name in wanted])
        skipped += [f"{n}: no such machine" for n in sorted(wanted - {m.name for m in registry.list()})]
        now = registry._clock()
        for old in [k for k, v in runs.items() if now - v["at"] > 900]:
            del runs[old]
        if not go:
            return JSONResponse({"job": None, "results": [], "skipped": skipped}, headers=_NO_STORE)
        if len(runs) >= 100:
            return JSONResponse({"error": "Too many commands running; try again in a minute."}, status_code=429)
        job = _secrets.token_urlsafe(12)
        state = runs[job] = {"at": now, "results": {m.name: {"name": m.name, "state": "running"} for m in go}}

        async def one(m) -> None:
            res = await hub.run_one(m, command, timeout)
            state["results"][m.name] = {"name": m.name, "state": "done", "exit": res.exit,
                                        "seconds": round(res.seconds, 1), "output": res.output,
                                        "error": res.error}
        for m in go:
            task = asyncio.create_task(one(m))
            run_tasks.add(task)
            task.add_done_callback(run_tasks.discard)
        log.info("dashboard: %s on %s", f"check {check}" if check else f"command ({len(command)} chars)",
                 [m.name for m in go])
        if check is None:      # the owner hears about every free-form command a browser sends
            await hub.tell_owner("Dashboard ran on " + ", ".join(m.name for m in go) + ":\n" + command[:500])
        return JSONResponse({"job": job, "results": list(state["results"].values()), "skipped": skipped},
                            headers=_NO_STORE)

    @app.get("/dash/run/{job}")
    async def dash_run_state(job: str, request: Request):
        from fastapi.responses import JSONResponse
        if not _signed_in(request):
            return JSONResponse({"error": "signed out"}, status_code=401, headers=_NO_STORE)
        state = runs.get(job)
        if state is None:
            return JSONResponse({"error": "unknown run"}, status_code=404, headers=_NO_STORE)
        results = list(state["results"].values())
        return JSONResponse({"results": results, "done": all(r["state"] == "done" for r in results)},
                            headers=_NO_STORE)

    @app.post("/dash/machine")
    async def dash_machine(request: Request):
        """Rename or forget a machine, or turn commands to it on or off."""
        from fastapi.responses import JSONResponse
        refused = _guard(request, need_hub=True)
        if refused is not None:
            return refused
        data = await _json(request)
        name, action, value = data.get("name"), data.get("action"), data.get("value")
        if not isinstance(name, str) or not name:
            return JSONResponse({"error": "bad request"}, status_code=400)
        if action == "rename" and isinstance(value, str):
            new = value.strip().lower()
            problem = hub.rename_machine(name, new) if new else "Type the new name."
            if problem:
                return JSONResponse({"error": problem}, status_code=400)
            log.info("dashboard: %s renamed to %s", name, new)
            return JSONResponse({"name": new}, headers=_NO_STORE)
        if action == "exec" and isinstance(value, bool):
            if not hub.set_exec(name, value):
                return JSONResponse({"error": f"No machine named {name}."}, status_code=404)
            log.info("dashboard: commands to %s turned %s", name, "on" if value else "off")
            return JSONResponse({"exec_ok": value}, headers=_NO_STORE)
        if action == "forget":
            if not hub.forget_machine(name):
                return JSONResponse({"error": f"No machine named {name}."}, status_code=404)
            log.info("dashboard: forgot %s", name)
            await hub.tell_owner(f"Dashboard: {name} was removed from the hub.")
            return JSONResponse({"forgotten": name}, headers=_NO_STORE)
        return JSONResponse({"error": "bad request"}, status_code=400)

    @app.post("/dash/link")
    async def dash_link(request: Request):
        """Let one machine ssh to another, or take that back."""
        from fastapi.responses import JSONResponse
        refused = _guard(request, need_hub=True)
        if refused is not None:
            return refused
        data = await _json(request)
        src, dst, action = data.get("from"), data.get("to"), data.get("action")
        if (not isinstance(src, str) or not isinstance(dst, str) or action not in ("link", "unlink")
                or not src or not dst or len(src) + len(dst) > 200 or any(c.isspace() for c in src + dst)):
            return JSONResponse({"error": "bad request"}, status_code=400)
        ok, msg = await hub.peer_link(action, src, dst)
        log.info("dashboard: %s %s -> %s: %s", action, src, dst, "ok" if ok else msg)
        if not ok:
            return JSONResponse({"error": msg}, status_code=400)
        return JSONResponse({"message": msg}, headers=_NO_STORE)

    @app.post("/dash/join")
    async def dash_join(request: Request):
        """A line that adds machines: one-time, or the reusable one (show, replace, turn off)."""
        from fastapi.responses import JSONResponse

        from onecmd.hub.machines import TOKEN_TTL
        refused = _guard(request, need_hub=True)
        if refused is not None:
            return refused
        kind = (await _json(request)).get("kind")
        if kind == "once":
            line = hub.join_line()
            return JSONResponse({"line": line, "windows": windows_line(line), "minutes": TOKEN_TTL // 60},
                                headers=_NO_STORE)
        if kind in ("invite", "invite_reset"):
            log.info("dashboard: invite line %s", "replaced" if kind == "invite_reset" else "shown")
            line = hub.invite_line(reset=kind == "invite_reset")
            return JSONResponse({"line": line, "windows": windows_line(line),
                                 "approval": registry._invite_approval}, headers=_NO_STORE)
        if kind == "invite_off":
            registry.disable_invite()
            log.info("dashboard: invite line turned off")
            return JSONResponse({"line": None}, headers=_NO_STORE)
        return JSONResponse({"error": "bad request"}, status_code=400)

    @app.post("/dash/decide")
    async def dash_decide(request: Request):
        """Approve or deny a machine that asked to join."""
        from fastapi.responses import JSONResponse
        refused = _guard(request, need_hub=True)
        if refused is not None:
            return refused
        data = await _json(request)
        name, approve = data.get("name"), data.get("approve")
        if not isinstance(name, str) or not isinstance(approve, bool):
            return JSONResponse({"error": "bad request"}, status_code=400)
        log.info("dashboard: %s %s", "approved" if approve else "denied", name)
        return JSONResponse({"message": hub._decide(approve, name)}, headers=_NO_STORE)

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
        ps = wants_powershell(request)
        if guesses.blocked(origin):
            return BLOCKED_PS if ps else BLOCKED_SCRIPT
        if not _TOKEN_RE.match(token) or not registry.link_valid(token):
            guesses.failed(origin)
            return EXPIRED_PS if ps else EXPIRED_SCRIPT
        return join_script_windows(public_url, token) if ps else join_script(public_url, token)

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
    async def poll(request: Request, authorization: str = Header(default="")) -> dict[str, Any]:
        mid = _machine(authorization)
        if broker is None:
            raise HTTPException(404, "remote commands are not enabled on this hub")
        deadline = asyncio.get_running_loop().time() + poll_hold
        while True:
            # An agent that restarted (an update, a crash) leaves its old poll
            # open here for a while.  A job handed to that one would be lost.
            if await request.is_disconnected():
                return {"job": None}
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
            finished = False
            try:
                while True:
                    chunk = await tun.to_machine.get()
                    if chunk is None:          # no more to send: a half-close, the answer may still come
                        finished = True
                        return
                    yield chunk
            finally:
                if not finished:
                    tun.close()
        return StreamingResponse(gen(), media_type="application/octet-stream")

    @app.post("/api/tunnel/{tid}/up")
    async def tunnel_up(request: Request, tid: str, authorization: str = Header(default="")):
        mid = _machine(authorization)
        tun = tunnels.get(tid, mid) if tunnels else None
        if tun is None:
            raise HTTPException(404, "no such tunnel")
        tun.up_attached.set()
        from starlette.requests import ClientDisconnect
        try:
            async for chunk in request.stream():
                if chunk:
                    tun.to_hub.put_nowait(chunk)
        except ClientDisconnect:              # the machine's end went away: the tunnel is over
            pass
        finally:
            tun.close()
        return {"ok": True}

    # A machine reaching another one (ssh between machines): the hub opens a
    # tunnel to the target as for `1cmd ssh`, and the asking machine holds the
    # other end with the same two half-streams.  Only for links the owner made.
    peers: dict[str, tuple[str, str, Any]] = {}          # id -> (asking machine, tunnel id, tunnel)

    @app.post("/api/tunnel/peer/open")
    async def peer_open(request: Request, authorization: str = Header(default="")) -> dict[str, Any]:
        src = _machine(authorization)
        if tunnels is None:
            raise HTTPException(404, "tunnels are not enabled on this hub")
        data = await _json(request)
        name, port = str(data.get("machine", "")), data.get("port", 22)
        if not isinstance(port, int) or not 0 < port < 65536:
            raise HTTPException(400, "bad port")
        now = registry._clock()
        dst = next((m for m in registry.list() if m.name == name), None)
        me = next((m for m in registry.list() if m.id == src), None)
        if me is None or not me.approved:
            raise HTTPException(403, "this machine is not approved")
        if dst is None or not registry.peer_linked(src, dst.id):
            raise HTTPException(403, f"{me.name} is not linked to {name!r}; on the hub: 1cmd link {me.name} {name}")
        if not dst.exec_ok:
            raise HTTPException(403, f"{name}: access is turned off")
        if not dst.online(now):
            raise HTTPException(409, f"{name} is offline")
        tid, tun = tunnels.create(dst.id, port)
        if not await tunnels.wait_attached(tun):
            tunnels.drop(tid)
            raise HTTPException(504, f"{name} did not open the tunnel in time")
        pid = secrets.token_urlsafe(12)
        peers[pid] = (src, tid, tun)

        async def unclaimed() -> None:            # the asking machine never attached
            await asyncio.sleep(30)
            if pid in peers and not tun.down_attached_peer:
                peers.pop(pid, None)
                tunnels.drop(tid)
        tun.down_attached_peer = False
        asyncio.get_running_loop().create_task(unclaimed())
        return {"id": pid}

    def _peer(pid: str, authorization: str):
        src = _machine(authorization)
        entry = peers.get(pid)
        if entry is None or entry[0] != src or entry[2].closed.is_set():
            raise HTTPException(404, "no such tunnel")
        return entry

    @app.get("/api/tunnel/peer/{pid}/down")
    async def peer_down(pid: str, authorization: str = Header(default="")):
        _src, tid, tun = _peer(pid, authorization)
        tun.down_attached_peer = True

        async def gen():
            try:
                while True:
                    chunk = await tun.to_hub.get()
                    if chunk is None:
                        return
                    yield chunk
            finally:
                peers.pop(pid, None)
                tunnels.drop(tid)
        return StreamingResponse(gen(), media_type="application/octet-stream")

    @app.post("/api/tunnel/peer/{pid}/up")
    async def peer_up(request: Request, pid: str, authorization: str = Header(default="")):
        _src, tid, tun = _peer(pid, authorization)
        try:
            async for chunk in request.stream():
                if chunk:
                    await tun.to_machine.put(chunk)
            await tun.to_machine.put(None)     # the asking side is done sending; the answer keeps coming
        except BaseException:
            peers.pop(pid, None)
            tunnels.drop(tid)
            raise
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
