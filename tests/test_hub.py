"""Tests for onecmd.hub (phase 1: login relay + Remote Control keep-alive)."""
from __future__ import annotations

import json
import shutil
import stat
import time
import uuid
from datetime import datetime, timedelta, timezone

import pytest

from onecmd.hub import claude_cli, login, tmuxctl
from onecmd.hub.bot import Hub, format_auth
from onecmd.hub.config import ConfigError, SessionSpec, parse
from onecmd.hub.login import LoginRelay, find_login_url, last_error_line
from onecmd.hub.rc import Supervisor, tmux_name
from onecmd.store import Store

NOW = datetime(2026, 12, 3, 12, 0, tzinfo=timezone.utc)
needs_tmux = pytest.mark.skipif(shutil.which("tmux") is None, reason="tmux not installed")

LOGIN_SCREEN = """Opening browser to sign in…
If the browser didn't open, visit:
https://claude.ai/oauth/authorize?code=true&client_id=abc&state=xyz
Paste code here if prompted >"""


def _status(**kw):
    base = dict(ok=True, logged_in=True, method="claude.ai", email="a@b.c",
                expires_at=NOW + timedelta(days=5))
    base.update(kw)
    return claude_cli.AuthStatus(**base)


# -- pure logic -------------------------------------------------------------

def test_parse_auth_status_logged_in():
    st = claude_cli.parse_auth_status(json.dumps({
        "loggedIn": True, "authMethod": "claude.ai", "email": "a@b.c",
        "loginExpiresAt": "2026-12-28T07:33:25.123Z"}))
    assert st.ok and st.remote_control_capable
    assert st.expires_at == datetime(2026, 12, 28, 7, 33, 25, 123000, tzinfo=timezone.utc)


def test_parse_auth_status_api_key_is_not_rc_capable():
    st = claude_cli.parse_auth_status('{"loggedIn": true, "authMethod": "api_key"}')
    assert st.ok and st.logged_in and not st.remote_control_capable


def test_parse_auth_status_garbage():
    assert not claude_cli.parse_auth_status("not json").ok
    assert not claude_cli.parse_auth_status("[1]").ok


def test_find_login_url_and_error_line():
    assert find_login_url(LOGIN_SCREEN) == \
        "https://claude.ai/oauth/authorize?code=true&client_id=abc&state=xyz"
    assert find_login_url("see https://example.com/docs") is None
    rejected = LOGIN_SCREEN + " bad\nThat doesn't look like the full code.\nPaste code here if prompted >"
    assert last_error_line(rejected) == "That doesn't look like the full code."


def test_format_auth_states():
    assert "4d 23h left" in format_auth(_status(), NOW + timedelta(minutes=30))
    assert ".login" in format_auth(_status(logged_in=False), NOW)
    assert "expired" in format_auth(_status(expires_at=NOW - timedelta(hours=1)), NOW)
    assert "needs a claude.ai sign-in" in format_auth(_status(method="api_key"), NOW)


def test_config_parse(tmp_path):
    cfg = parse({"telegram": {"token": "t"}, "owner_id": 7,
                 "session": [{"name": "face", "dir": str(tmp_path), "permission_mode": "plan"}]},
                env={})
    assert cfg.token == "t" and cfg.owner_id == 7
    assert cfg.sessions == (SessionSpec("face", str(tmp_path), "plan"),)
    assert parse({}, env={"ONECMD_TELEGRAM_TOKEN": "e"}).token == "e"


@pytest.mark.parametrize("session", [
    {"name": "Bad Name", "dir": "/tmp"},
    {"name": "login", "dir": "/tmp"},
    {"name": "a", "dir": "/definitely/not/here"},
    {"name": "a", "dir": "/tmp", "permission_mode": "yolo"},
    {"name": "a; rm -rf /", "dir": "/tmp"},
])
def test_config_rejects(session):
    with pytest.raises(ConfigError):
        parse({"session": [session]}, env={})


def test_config_rejects_duplicate(tmp_path):
    s = {"name": "a", "dir": str(tmp_path)}
    with pytest.raises(ConfigError):
        parse({"session": [s, s]}, env={})


def test_tmuxctl_rejects_bad_names():
    for bad in ("", "a b", "x;y", "../x", "A"):
        with pytest.raises(ValueError):
            tmuxctl.capture(bad)


# -- auth notices -----------------------------------------------------------

def _hub(tmp_path, **kw):
    store = Store(str(tmp_path / "s.sqlite"))
    return Hub(store, Supervisor((), "claude", store), "claude", **kw), store


def test_auth_notice_warns_once_per_expiry(tmp_path):
    hub, _ = _hub(tmp_path)
    assert hub.auth_notice(_status(), NOW) is None                       # 5 days left
    soon = _status(expires_at=NOW + timedelta(hours=20))
    assert "expires in 20h" in hub.auth_notice(soon, NOW)
    assert hub.auth_notice(soon, NOW) is None                            # not repeated
    renewed = _status(expires_at=NOW + timedelta(days=7, hours=20))
    assert hub.auth_notice(renewed, NOW) is None
    assert hub.auth_notice(renewed, NOW + timedelta(days=7)) is not None  # next cycle warns again


def test_auth_notice_logged_out_once_then_resets(tmp_path):
    hub, _ = _hub(tmp_path)
    out = _status(logged_in=False)
    assert "signed out" in hub.auth_notice(out, NOW)
    assert hub.auth_notice(out, NOW) is None
    assert hub.auth_notice(_status(), NOW) is None
    assert "signed out" in hub.auth_notice(out, NOW)
    assert hub.auth_notice(claude_cli.AuthStatus(ok=False, error="x"), NOW) is None


# -- chat commands ----------------------------------------------------------

class FakeConnector:
    def __init__(self):
        self.sent, self.deleted = [], []

    async def send_message(self, chat_id, text, **kw):
        self.sent.append((chat_id, text))
        return "1"

    async def delete_message(self, chat_id, message_id):
        self.deleted.append(message_id)


async def test_only_owner_is_answered(tmp_path):
    hub, store = _hub(tmp_path, owner_id=42)
    c = FakeConnector()
    await hub.on_message(c, "99", "99", ".help")
    assert c.sent == []
    await hub.on_message(c, "42", "42", ".help")
    assert len(c.sent) == 1 and ".login" in c.sent[0][1]
    assert store.get("hub.chat_id") == "42"


async def test_first_user_becomes_owner_and_unknown_command(tmp_path):
    hub, _ = _hub(tmp_path)
    c = FakeConnector()
    await hub.on_message(c, "5", "5", "/start")
    assert "owner" in c.sent[0][1]
    await hub.on_message(c, "6", "6", ".help")
    assert len(c.sent) == 1
    await hub.on_message(c, "5", "5", "hello")
    assert "Unknown command" in c.sent[-1][1]
    await hub.on_message(c, "5", "5", ".restart nope")
    assert "Unknown session" in c.sent[-1][1]


# -- against real tmux, with a stand-in for the claude CLI --------------------

FAKE_CLAUDE = r'''#!/bin/bash
D="$(cd "$(dirname "$0")" && pwd)"
case "$1 $2" in
  "auth status") cat "$D/status.json"; exit 0 ;;
  "auth login")
    echo "Opening browser to sign in…"
    echo "If the browser didn't open, visit:"
    echo "https://claude.ai/oauth/authorize?code=true&client_id=abc&scope=user%3Ainference&state=0123456789012345678901234567890123456789012345678901234567890123456789012345678901234567890123456789012345678901234567890123456789012345678901234567890123456789012345678901234567890123456789"
    while true; do
      printf "Paste code here if prompted > "
      read -r code
      if [ "$code" = "goodcode#state1234" ]; then
        printf '{"loggedIn": true, "authMethod": "claude.ai", "loginExpiresAt": "2027-01-01T00:00:00Z"}' > "$D/status.json"
        echo "Login successful."; exit 0
      fi
      echo "That doesn't look like the full code. Copy all of it, including the # in the middle."
    done ;;
esac
if [ "$1" = "remote-control" ]; then
  echo "$@" >> "$D/rc_calls"
  env > "$D/rc_env"
  [ -e "$D/rc_fail" ] && { echo "Workspace not trusted"; exit 1; }
  case " $* " in *" --continue "*) [ -e "$D/can_continue" ] || { echo "No session recorded here"; exit 1; } ;; esac
  if [ -e "$D/ask_trust" ]; then printf "Trust $PWD? [y/N] "; read -r a; echo "$a" > "$D/trust_answer"; [ "$a" = y ] || exit 1; fi
  if [ -e "$D/ask_enable" ]; then printf "Enable Remote Control? (y/n) "; read -r a; echo "$a" > "$D/enable_answer"; fi
  echo "Remote Control active"; exec sleep 600
fi
exit 2
'''


@pytest.fixture
def fake(tmp_path, monkeypatch):
    path = tmp_path / "claude"
    path.write_text(FAKE_CLAUDE)
    path.chmod(path.stat().st_mode | stat.S_IEXEC)
    (tmp_path / "status.json").write_text('{"loggedIn": false}')
    # Unique tmux names so parallel/aborted runs never touch real hub sessions.
    monkeypatch.setattr(tmuxctl, "PREFIX", f"1cmdtest-{uuid.uuid4().hex[:6]}-")
    yield tmp_path
    for name in ("login", "rc-a", "rc-b", "rc-ops"):
        tmuxctl.kill(name)


def _wait(cond, timeout=8.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.1)
    return False


@needs_tmux
def test_login_relay_end_to_end(fake):
    claude = str(fake / "claude")
    relay = LoginRelay(claude, result_timeout=15)
    url = relay.start()
    assert url.startswith("https://claude.ai/oauth/authorize?") and url.endswith("6789")
    assert len(url) > 250                         # wrapped on screen, still whole
    assert relay.awaiting_code

    assert not relay.submit("has space").ok       # never typed into the terminal
    bad = relay.submit("wrongcode123")
    assert not bad.ok and "full code" in bad.message
    assert relay.awaiting_code                    # can try again

    good = relay.submit("goodcode#state1234")
    assert good.ok
    assert not relay.awaiting_code
    assert tmuxctl.state(login.SESSION) is None
    assert claude_cli.auth_status(claude).remote_control_capable


@needs_tmux
def test_login_relay_reports_when_no_link(fake):
    (fake / "claude").write_text("#!/bin/bash\necho 'something new'; sleep 30\n")
    with pytest.raises(login.LoginError, match="something new"):
        LoginRelay(str(fake / "claude"), url_timeout=3).start()


class Clock:
    def __init__(self):
        self.t = 1_000_000.0

    def __call__(self):
        return self.t


def _sup(fake, clock, names=("a",), trust=False):
    store = Store(str(fake / "s.sqlite"))
    specs = tuple(SessionSpec(n, str(fake), trust=trust) for n in names)
    return Supervisor(specs, str(fake / "claude"), store, clock=clock), store


def _alive(name):
    st = tmuxctl.state(tmux_name(name))
    return st is not None and not st.dead


@needs_tmux
def test_supervisor_starts_and_restarts_with_continue(fake, monkeypatch):
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-should-not-leak")
    clock = Clock()
    sup, _ = _sup(fake, clock, names=("a", "b"))
    assert sup.tick() == []                               # first start is not news
    assert _wait(lambda: _alive("a") and _alive("b"))
    assert _wait(lambda: (fake / "rc_calls").exists())
    assert "--continue" not in (fake / "rc_calls").read_text()
    assert _wait(lambda: (fake / "rc_env").exists())
    assert "ANTHROPIC_API_KEY" not in (fake / "rc_env").read_text()
    assert [s.state for s in sup.status()] == ["running", "running"]

    clock.t += 600
    sup.tick()                                            # records last_alive
    (fake / "can_continue").touch()
    tmuxctl.kill(tmux_name("a"))                          # simulate a crash
    clock.t += 60
    events = sup.tick()
    assert len(events) == 1 and "a had stopped" in events[0] and "same conversation" in events[0]
    calls = lambda: (fake / "rc_calls").read_text().splitlines()
    assert _wait(lambda: len(calls()) == 3), calls()           # a, b, then a again
    assert calls()[-1].endswith("--name a --continue")
    assert _alive("b")


@needs_tmux
def test_supervisor_falls_back_when_continue_fails(fake):
    clock = Clock()
    sup, store = _sup(fake, clock)
    store.set("rc.last_alive.a", str(clock.t - 60))       # was alive a minute ago
    sup.tick()                                            # tries --continue; fake refuses
    assert _wait(lambda: (st := tmuxctl.state(tmux_name("a"))) is not None and st.dead)
    clock.t += 5
    assert sup.tick() == []                               # silent fresh start
    log = fake / "rc_calls"
    assert _wait(lambda: log.exists() and len(log.read_text().splitlines()) == 2)
    calls = log.read_text().splitlines()
    assert calls[0].endswith("--continue") and not calls[1].endswith("--continue")


@needs_tmux
def test_supervisor_gives_up_then_manual_restart(fake):
    (fake / "rc_fail").touch()
    clock = Clock()
    sup, _ = _sup(fake, clock)
    events = []
    for _ in range(6):
        events += sup.tick()
        _wait(lambda: (st := tmuxctl.state(tmux_name("a"))) is not None and st.dead)
        clock.t += 5
    assert len(events) == 1
    assert "stopped retrying" in events[0] and "Workspace not trusted" in events[0]
    assert sup.status()[0].state == "failing"
    n = len((fake / "rc_calls").read_text().splitlines())
    sup.tick()
    assert len((fake / "rc_calls").read_text().splitlines()) == n   # really stopped

    (fake / "rc_fail").unlink()
    assert sup.restart("a")
    assert _wait(lambda: _alive("a"))
    assert sup.status()[0].state == "running"


@needs_tmux
def test_supervisor_answers_enable_prompt(fake):
    (fake / "ask_enable").touch()
    sup, _ = _sup(fake, Clock())
    sup.tick()
    assert _wait(lambda: "Enable Remote Control?" in tmuxctl.capture(tmux_name("a")))
    sup.tick()
    assert _wait(lambda: (fake / "enable_answer").exists())
    assert (fake / "enable_answer").read_text().strip() == "y"
    assert _alive("a")


@needs_tmux
def test_supervisor_trust_prompt_reported_once_then_answered_by_user(fake):
    (fake / "ask_trust").touch()
    sup, _ = _sup(fake, Clock())
    sup.tick()
    assert _wait(lambda: "Trust" in tmuxctl.capture(tmux_name("a")))
    events = sup.tick()
    assert len(events) == 1 and "waiting for an answer" in events[0] and ".keys a y" in events[0]
    assert events[0].buttons == [("Trust", "keys:a:y"), ("Don't trust", "keys:a:n")]
    assert sup.tick() == []                               # not repeated
    assert sup.status()[0].state == "waiting"
    assert not (fake / "trust_answer").exists()           # never answered on its own
    tmuxctl.send_text(tmux_name("a"), "y")
    tmuxctl.send_enter(tmux_name("a"))
    assert _wait(lambda: "Remote Control active" in tmuxctl.capture(tmux_name("a")))
    assert sup.tick() == [] and sup.status()[0].state == "running"


@needs_tmux
def test_supervisor_trust_prompt_auto_when_configured(fake):
    (fake / "ask_trust").touch()
    sup, _ = _sup(fake, Clock(), trust=True)
    sup.tick()
    assert _wait(lambda: "Trust" in tmuxctl.capture(tmux_name("a")))
    assert sup.tick() == []
    assert _wait(lambda: (fake / "trust_answer").exists())
    assert (fake / "trust_answer").read_text().strip() == "y"


@needs_tmux
def test_supervisor_adopts_running_session_and_reports_its_crash(fake):
    clock = Clock()
    first, store = _sup(fake, clock)
    first.tick()
    assert _wait(lambda: _alive("a"))
    # A new hub process: same store, no memory of having started anything.
    second = Supervisor((SessionSpec("a", str(fake)),), str(fake / "claude"), store, clock=clock)
    assert _wait(lambda: (fake / "rc_calls").exists())
    assert second.tick() == []
    assert len((fake / "rc_calls").read_text().splitlines()) == 1    # adopted, not restarted
    tmuxctl.kill(tmux_name("a"))
    clock.t += 30
    events = second.tick()
    assert len(events) == 1 and "had stopped; restarted" in events[0]
    assert _wait(lambda: _alive("a"))


@needs_tmux
def test_kill_waits_for_process_exit(fake):
    assert tmuxctl.start("rc-a", ["sleep", "300"])
    pid = tmuxctl.pane_pid("rc-a")
    assert pid
    tmuxctl.kill("rc-a")
    with pytest.raises(ProcessLookupError):
        import os
        os.kill(pid, 0)


@needs_tmux
async def test_chat_login_flow_and_screen_keys(fake):
    claude = str(fake / "claude")
    store = Store(str(fake / "s.sqlite"))
    sup = Supervisor((SessionSpec("a", str(fake)),), claude, store)
    hub = Hub(store, sup, claude, owner_id=1, relay=LoginRelay(claude, result_timeout=15))
    c = FakeConnector()

    await hub.on_message(c, "1", "1", ".status")
    assert "signed out" in c.sent[-1][1] and "a: stopped" in c.sent[-1][1]

    await hub.on_message(c, "1", "1", ".login")
    assert "https://claude.ai/oauth/authorize?" in c.sent[-1][1]

    await hub.on_message(c, "1", "1", ".screen login")
    assert "Paste code here" in c.sent[-1][1]

    class Raw:                      # stands in for a telegram Update
        class effective_message:
            message_id = 77

    await hub.on_message(c, "1", "1", "wrongcode123", Raw)
    assert "full code" in c.sent[-1][1] and c.deleted == ["77"]

    await hub.on_message(c, "1", "1", "goodcode#state1234", Raw)
    assert c.sent[-1][1].startswith("Signed in.") and "Restarted: a" in c.sent[-1][1]
    assert c.deleted == ["77", "77"]
    assert _wait(lambda: _alive("a"))

    # After login, a stray message is not mistaken for a code.
    await hub.on_message(c, "1", "1", "hello")
    assert "Unknown command" in c.sent[-1][1]

    await hub.on_message(c, "1", "1", ".sessions")
    assert "a: running" in c.sent[-1][1]
    await hub.on_message(c, "1", "1", ".keys a")
    assert "Usage" in c.sent[-1][1]


# -- onboarding: pairing code and sessions added from chat --------------------

async def test_pair_code_gates_ownership(tmp_path):
    hub, store = _hub(tmp_path, pair_code="482913")
    c = FakeConnector()
    await hub.on_message(c, "9", "9", "/start")
    await hub.on_message(c, "9", "9", ".status")
    await hub.on_message(c, "9", "9", "482914")
    assert c.sent == [] and store.get("owner_id") is None       # silent, still unclaimed
    await hub.on_message(c, "5", "5", "482913")
    assert "owner" in c.sent[0][1] and store.get("owner_id") == "5"
    await hub.on_message(c, "9", "9", "482913")                 # code is dead once claimed
    assert len(c.sent) == 1


def test_resolve_session_dir(tmp_path):
    from onecmd.hub.config import resolve_session_dir
    home = tmp_path / "home"
    home.mkdir()
    made = resolve_session_dir("~/apps/face", home=str(home))
    assert made == str((home / "apps" / "face").resolve()) and (home / "apps" / "face").is_dir()
    assert resolve_session_dir("apps/face", home=str(home)) == made
    outside = tmp_path / "elsewhere"
    with pytest.raises(ConfigError):                            # never created outside home
        resolve_session_dir(str(outside), home=str(home))
    assert not outside.exists()
    with pytest.raises(ConfigError):
        resolve_session_dir("~/../elsewhere2", home=str(home))
    outside.mkdir()
    assert resolve_session_dir(str(outside), home=str(home)) == str(outside.resolve())


@needs_tmux
async def test_add_and_remove_session_from_chat(fake):
    from onecmd.hub.config import stored_sessions
    claude = str(fake / "claude")
    (fake / "ask_trust").touch()
    store = Store(str(fake / "s.sqlite"))
    sup = Supervisor((), claude, store)
    hub = Hub(store, sup, claude, owner_id=1)
    c = FakeConnector()
    work = fake / "proj"
    work.mkdir()

    await hub.on_message(c, "1", "1", ".add Bad! x")
    assert "Name:" in c.sent[-1][1]
    await hub.on_message(c, "1", "1", f".add a {fake}/nope/../../../../etc/zzz")
    assert "Cannot use that folder" in c.sent[-1][1]
    await hub.on_message(c, "1", "1", f".add a {work}")
    assert "Starting a" in c.sent[-1][1]
    assert [s.name for s in stored_sessions(store)] == ["a"]
    await hub.on_message(c, "1", "1", f".add a {work}")
    assert "already" in c.sent[-1][1]

    assert _wait(lambda: "Trust" in tmuxctl.capture(tmux_name("a")))
    assert sup.tick() == []                     # .add trusts the folder you named
    assert _wait(lambda: "Remote Control active" in tmuxctl.capture(tmux_name("a")))

    # Survives a hub restart: a new supervisor built from the store adopts it.
    again = Supervisor(stored_sessions(store), claude, store)
    assert again.tick() == [] and again.status()[0].state == "running"

    await hub.on_message(c, "1", "1", ".remove a")
    assert "Removed a" in c.sent[-1][1]
    assert stored_sessions(store) == () and tmuxctl.state(tmux_name("a")) is None
    assert work.is_dir()


# -- machines: join link, agent, registry --------------------------------------

import io
import os
import socket
import subprocess
import sys
import threading

from onecmd.hub.machines import Registry, clean_name, summarize
from onecmd.hub.web import AGENT_FILE, create_app, join_script

INV = {"hostname": "GPU-Box.lan", "cpus": 64, "mem_mb": 515000, "docker": "27.1",
       "gpus": [{"name": "A100", "vram_mb": 81920}, {"name": "A100", "vram_mb": 81920}],
       "disk_total_gb": 900, "disk_free_gb": 400, "os": "Ubuntu 22.04"}


def test_registry_token_is_single_use_and_expires(tmp_path):
    clock = Clock()
    reg = Registry(str(tmp_path / "m.sqlite"), clock=clock)
    t = reg.new_token()
    assert reg.token_valid(t) and not reg.token_valid("nope")
    machine, secret = reg.join(t, INV)
    assert machine.name == "a100x2"
    assert reg.join(t, INV) is None and not reg.token_valid(t)      # used
    assert reg.join("made-up-token-000000", INV) is None
    t2 = reg.new_token()
    clock.t += 16 * 60
    assert not reg.token_valid(t2) and reg.join(t2, INV) is None    # expired
    t3 = reg.new_token()
    assert reg.join(t3, INV)[0].name == "a100x2-2"                  # same hostname, new name

    assert reg.authenticate(f"{machine.id}.{secret}") == machine.id
    assert reg.authenticate(f"{machine.id}.wrong") is None
    assert reg.authenticate(f"nobody.{secret}") is None
    assert reg.authenticate("garbage") is None
    raw = (tmp_path / "m.sqlite").read_bytes()
    assert secret.encode() not in raw and t3.encode() not in raw    # only digests on disk

    clock.t += 200
    assert not reg.list()[0].online(clock.t)
    reg.heartbeat(machine.id, None)
    assert reg.list()[0].online(clock.t)
    assert reg.forget("a100x2") and not reg.forget("a100x2")
    assert reg.authenticate(f"{machine.id}.{secret}") is None


def test_clean_name_and_summary():
    assert clean_name("GPU_Box 1.corp.example.com") == "gpu-box-1"
    assert clean_name("$(reboot)") == "reboot" and clean_name("") == "machine"
    s = summarize(INV)
    assert s.startswith("2× A100 80GB · 64 cpu · 503 GB RAM") and "docker 27.1" in s
    assert summarize({}).startswith("no GPU")


def test_join_script_quotes_its_inputs():
    script = join_script("https://hub.example.com/", "tok'; rm -rf ~; '")
    assert "HUB=https://hub.example.com\n" in script
    assert "TOKEN='tok'\"'\"'; rm -rf ~; '\"'\"''\n" in script


@pytest.mark.parametrize("url,ok", [
    ("https://hub.example.com", True), ("http://localhost:8787", True),
    ("http://hub.example.com", False), ("ftp://x", False), ("hub.example.com", False)])
def test_config_public_url(url, ok):
    if ok:
        assert parse({"public_url": url + "/"}, env={}).public_url == url
    else:
        with pytest.raises(ConfigError):
            parse({"public_url": url}, env={})


async def test_join_command_needs_public_url(tmp_path):
    hub, _ = _hub(tmp_path, owner_id=1)
    c = FakeConnector()
    await hub.on_message(c, "1", "1", ".join")
    assert "public_url" in c.sent[-1][1]
    await hub.on_message(c, "1", "1", ".machines")
    assert "No machines yet" in c.sent[-1][1]


def test_machine_notices_offline_and_back(tmp_path):
    clock = Clock()
    reg = Registry(str(tmp_path / "m.sqlite"), clock=clock)
    store = Store(str(tmp_path / "s.sqlite"))
    hub = Hub(store, Supervisor((), "claude", store), "claude", registry=reg,
              public_url="https://h.example")
    m, _ = reg.join(reg.new_token(), INV)
    assert hub.machine_notices() == []            # first sighting is not news
    clock.t += 100
    assert hub.machine_notices() == []            # a missed beat or two is not offline
    clock.t += 100
    assert hub.machine_notices() == ["a100x2 went offline (no check-in for 3m)."]
    assert hub.machine_notices() == []
    reg.heartbeat(m.id, None)
    assert hub.machine_notices() == ["a100x2 is back online."]


@pytest.fixture
def live_hub(tmp_path):
    """A real hub API on a local port, plus a Hub wired to a fake chat."""
    import asyncio
    import uvicorn
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    with socket.socket() as s2:
        s2.bind(("127.0.0.1", 0))
        pport = s2.getsockname()[1]
    url = f"http://127.0.0.1:{port}"
    from onecmd.hub.jobs import Broker
    from onecmd.hub.tunnel import Tunnels
    reg = Registry(str(tmp_path / "m.sqlite"))
    store = Store(str(tmp_path / "s.sqlite"))
    broker = Broker()
    tunnels = Tunnels(broker)
    hub = Hub(store, Supervisor((), "claude", store), "claude", owner_id=1,
              registry=reg, public_url=url, broker=broker)
    conn = FakeConnector()
    conn.proxy_port = pport
    hub.bind(conn)
    store.set("hub.chat_id", "1")
    server = uvicorn.Server(uvicorn.Config(
        create_app(reg, url, on_joined=hub.on_machine_joined, broker=broker, poll_hold=2.0, hub=hub,
                   tunnels=tunnels, proxy_host="127.0.0.1", proxy_port=pport),
        host="127.0.0.1", port=port, log_level="error"))
    thread = threading.Thread(target=lambda: asyncio.run(server.serve()), daemon=True)
    thread.start()
    assert _wait(lambda: server.started)
    yield hub, conn, reg, url
    server.should_exit = True
    thread.join(5)


async def test_one_line_join_end_to_end(live_hub, tmp_path):
    """.join in chat -> paste the line on a 'new machine' -> it shows up."""
    import asyncio
    hub, conn, reg, url = live_hub
    await hub.on_message(conn, "1", "1", ".join")
    line = conn.sent[-1][1].split("<code>")[1].split("</code>")[0]
    assert line.startswith(f"curl -fsSL {url}/j/") and line.endswith(" | sh")

    home = tmp_path / "newmachine"
    home.mkdir()
    env = {"HOME": str(home), "PATH": os.environ["PATH"], "ONECMD_NO_SERVICE": "1"}

    def sh(cmd):
        return subprocess.run(["sh", "-c", cmd], env=env, capture_output=True, text=True, timeout=60)

    r = await asyncio.to_thread(sh, line)
    assert r.returncode == 0, r.stderr
    assert "joined as" in r.stdout

    state = home / ".1cmd" / "agent.json"
    assert stat.S_IMODE(state.stat().st_mode) == 0o600
    assert stat.S_IMODE((home / ".1cmd").stat().st_mode) == 0o700
    machines = reg.list()
    assert len(machines) == 1 and machines[0].inventory["cpus"] >= 1
    assert _wait(lambda: any("joined." in t for _, t in conn.sent))     # owner was told

    # The same line a second time is refused and enrols nothing.
    r2 = await asyncio.to_thread(sh, line)
    assert r2.returncode != 0 and "expired or was already used" in r2.stderr
    assert len(reg.list()) == 1

    # The agent checks in with the secret it was given.
    agent = [sys.executable, str(home / ".1cmd" / "agent.py"), "run", "--once"]
    before = reg.list()[0].last_seen
    await asyncio.sleep(0.05)
    r3 = await asyncio.to_thread(subprocess.run, agent, env=env, capture_output=True, text=True, timeout=60)
    assert r3.returncode == 0, r3.stderr
    assert reg.list()[0].last_seen > before

    await hub.on_message(conn, "1", "1", ".machines")
    assert f"{machines[0].name} — online" in conn.sent[-1][1]

    # Forgotten machines are rejected, and the agent stops for good (exit 0).
    await hub.on_message(conn, "1", "1", f".forget {machines[0].name}")
    r4 = await asyncio.to_thread(subprocess.run, [a for a in agent if a != "--once"], env=env,
                                 capture_output=True, text=True, timeout=60)
    assert r4.returncode == 0 and "no longer knows this machine" in r4.stderr


async def test_api_rejects_bad_requests(live_hub):
    import asyncio
    import urllib.error
    import urllib.request
    _, _, reg, url = live_hub

    def post(path, body, auth=None):
        req = urllib.request.Request(url + path, data=body, method="POST",
                                     headers={"Content-Type": "application/json"})
        if auth:
            req.add_header("Authorization", auth)
        try:
            return urllib.request.urlopen(req, timeout=10).status
        except urllib.error.HTTPError as e:
            return e.code

    assert await asyncio.to_thread(post, "/api/join", b'{"token": "x", "inventory": {}}') == 403
    assert await asyncio.to_thread(post, "/api/join", b'[1]') == 400
    assert await asyncio.to_thread(post, "/api/join", b'{"token": 5}') == 400
    assert await asyncio.to_thread(post, "/api/heartbeat", b'{}') == 401
    assert await asyncio.to_thread(post, "/api/heartbeat", b'{}', "Bearer a.b") == 401
    assert await asyncio.to_thread(post, "/api/join", b'{"token":"' + b"a" * 70000 + b'"}') == 413
    assert reg.list() == []


def test_agent_is_stdlib_only_and_py38_syntax():
    import ast
    tree = ast.parse(AGENT_FILE.read_text(), feature_version=(3, 8))
    mods = {n.names[0].name.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.Import)}
    mods |= {n.module.split(".")[0] for n in ast.walk(tree) if isinstance(n, ast.ImportFrom)}
    assert mods <= set(sys.stdlib_module_names), mods - set(sys.stdlib_module_names)


# -- standing invite: reusable line, owner approves each machine ---------------

def test_registry_invite_makes_pending_machines(tmp_path):
    from onecmd.hub.machines import MAX_PENDING, PENDING_TTL
    clock = Clock()
    reg = Registry(str(tmp_path / "m.sqlite"), clock=clock, invite_approval=True)
    assert reg.invite_key() is None and reg.join("x" * 24, INV) is None
    key = reg.reset_invite()
    assert reg.link_valid(key) and not reg.link_valid(key + "x")
    m, secret = reg.join(key, INV, origin="203.0.113.9")
    assert not m.approved and m.origin == "203.0.113.9"
    assert reg.list() == [] and [p.name for p in reg.list(pending=True)] == ["a100x2"]
    assert reg.authenticate(f"{m.id}.{secret}") == m.id and not reg.is_approved(m.id)
    assert reg.join(key, INV)[0].name == "a100x2-2"            # the line is reusable
    assert reg.approve("a100x2") and not reg.approve("a100x2")
    assert reg.is_approved(m.id) and [x.name for x in reg.list()] == ["a100x2"]

    for _ in range(MAX_PENDING - 1):
        assert isinstance(reg.join(key, INV), tuple)
    assert reg.join(key, INV) == "full"                          # cannot be flooded
    one_time = reg.new_token()
    assert reg.join(one_time, INV)[0].approved                   # .join still works when full
    clock.t += PENDING_TTL + 1
    assert isinstance(reg.join(key, INV), tuple)                 # stale requests were dropped
    assert len(reg.list(pending=True)) == 1 and len(reg.list()) == 2

    new = reg.reset_invite()
    assert reg.join(key, INV) is None and reg.link_valid(new)    # old line is dead
    reg.disable_invite()
    assert reg.join(new, INV) is None


def test_registry_migrates_old_database(tmp_path):
    import sqlite3
    db = str(tmp_path / "m.sqlite")
    c = sqlite3.connect(db)
    c.execute("CREATE TABLE machines(id TEXT PRIMARY KEY, name TEXT UNIQUE, secret_hash TEXT,"
              " joined_at REAL, last_seen REAL, inventory TEXT)")
    c.execute("INSERT INTO machines VALUES('a','old','h',1,1,'{}')")
    c.commit(); c.close()
    assert [m.name for m in Registry(db).list()] == ["old"]      # existing machines stay approved


class ButtonConnector(FakeConnector):
    def __init__(self):
        super().__init__()
        self.buttons, self.answered = [], []

    async def send_message(self, chat_id, text, **kw):
        self.buttons.append(kw.get("buttons"))
        return await super().send_message(chat_id, text, **kw)

    async def answer_callback(self, callback_id):
        self.answered.append(callback_id)


async def test_invite_line_then_approve_end_to_end(live_hub, tmp_path):
    import asyncio
    hub, _, reg, url = live_hub
    reg._invite_approval = True
    conn = ButtonConnector()
    hub.bind(conn)
    await hub.on_message(conn, "1", "1", ".invite")
    line = conn.sent[-1][1].split("<code>")[1].split("</code>")[0]
    await hub.on_message(conn, "1", "1", ".invite")
    assert line in conn.sent[-1][1]                              # same line every time

    def run_on(home):
        home.mkdir()
        env = {"HOME": str(home), "PATH": os.environ["PATH"], "ONECMD_NO_SERVICE": "1"}
        r = subprocess.run(["sh", "-c", line], env=env, capture_output=True, text=True, timeout=60)
        return r, env

    r, env = await asyncio.to_thread(run_on, tmp_path / "m1")
    assert r.returncode == 0 and "waiting for the hub owner to approve" in r.stdout
    assert reg.list() == []
    assert _wait(lambda: any("asks to join" in t for _, t in conn.sent))
    name = reg.list(pending=True)[0].name
    assert conn.buttons[-1] == [("Approve", f"ok:{name}"), ("Deny", f"no:{name}")]
    await hub.on_message(conn, "1", "1", ".machines")
    assert "waiting for your approval" in conn.sent[-1][1]

    # While pending, the machine cannot rewrite what the owner is looking at.
    import json, urllib.request
    st = json.loads((tmp_path / "m1" / ".1cmd" / "agent.json").read_text())

    def beat():
        req = urllib.request.Request(
            url + "/api/heartbeat", method="POST",
            data=json.dumps({"inventory": {"hostname": "x", "gpus": [{"name": "H100", "vram_mb": 81920}] * 8}}).encode(),
            headers={"Content-Type": "application/json", "Authorization": f"Bearer {st['id']}.{st['secret']}"})
        return json.loads(urllib.request.urlopen(req, timeout=10).read())

    assert (await asyncio.to_thread(beat))["pending"] is True
    assert reg.list(pending=True)[0].inventory.get("gpus") != [{"name": "H100", "vram_mb": 81920}] * 8

    # A stranger pressing the button changes nothing; the owner's press approves.
    await hub.on_callback(conn, "9", "9", f"ok:{name}", "cb0")
    assert reg.list() == [] and conn.answered == []
    await hub.on_callback(conn, "1", "1", f"ok:{name}", "cb1")
    assert conn.sent[-1][1] == f"{name} is in." and conn.answered == ["cb1"]
    assert [m.name for m in reg.list()] == [name]
    assert (await asyncio.to_thread(beat))["pending"] is False

    # Second machine with the same line, denied: its agent stops for good.
    r2, env2 = await asyncio.to_thread(run_on, tmp_path / "m2")
    assert r2.returncode == 0
    name2 = reg.list(pending=True)[0].name
    await hub.on_message(conn, "1", "1", f".deny {name2}")
    assert "Denied" in conn.sent[-1][1] and reg.list(pending=True) == []
    r3 = await asyncio.to_thread(
        subprocess.run, [sys.executable, str(tmp_path / "m2" / ".1cmd" / "agent.py"), "run"],
        env=env2, capture_output=True, text=True, timeout=60)
    assert r3.returncode == 0 and "no longer knows this machine" in r3.stderr

    await hub.on_message(conn, "1", "1", ".approve nobody")
    assert "No join request" in conn.sent[-1][1]
    await hub.on_message(conn, "1", "1", ".invite off")
    r4, _ = await asyncio.to_thread(run_on, tmp_path / "m3")
    assert r4.returncode != 0 and reg.list(pending=True) == []


# -- short join codes and the guess limit ---------------------------------------

def test_join_codes_are_short_and_case_insensitive(tmp_path):
    from onecmd.hub.machines import CODE_ALPHABET, CODE_LEN
    reg = Registry(str(tmp_path / "m.sqlite"))
    codes = {reg.new_token() for _ in range(50)}
    assert len(codes) == 50
    assert all(len(c) == CODE_LEN and set(c) <= set(CODE_ALPHABET) for c in codes)
    assert not set("01loi") & set(CODE_ALPHABET)
    code = codes.pop()
    assert reg.link_valid(code.upper()) and reg.join(f" {code.upper()} ", INV)[0].approved
    key = reg.reset_invite()
    assert len(key) == CODE_LEN and reg.join(key.upper(), INV)[0].approved


def test_guess_limiter(tmp_path):
    from onecmd.hub.machines import FAILS_PER_ORIGIN, FAILS_TOTAL, FAIL_WINDOW, GuessLimiter
    clock = Clock()
    g = GuessLimiter(clock)
    for _ in range(FAILS_PER_ORIGIN):
        assert not g.blocked("a")
        g.failed("a")
    assert g.blocked("a") and not g.blocked("b")          # one address cannot lock out another
    clock.t += FAIL_WINDOW + 1
    assert not g.blocked("a")
    for i in range(FAILS_TOTAL):
        g.failed(f"ip{i}")
    assert g.blocked("never-seen")                         # spread-out guessing is capped too
    clock.t += FAIL_WINDOW + 1
    assert not g.blocked("never-seen")


async def test_wrong_codes_get_blocked_over_http(live_hub):
    import asyncio, urllib.error, urllib.request
    from onecmd.hub.machines import FAILS_PER_ORIGIN
    hub, conn, reg, url = live_hub

    def get(code):
        return urllib.request.urlopen(f"{url}/j/{code}", timeout=10).read().decode()

    def join(code):
        req = urllib.request.Request(url + "/api/join", method="POST",
                                     data=('{"token":"%s","inventory":{}}' % code).encode(),
                                     headers={"Content-Type": "application/json"})
        try:
            return urllib.request.urlopen(req, timeout=10).status
        except urllib.error.HTTPError as e:
            return e.code

    good = reg.new_token()
    for i in range(FAILS_PER_ORIGIN):
        assert "expired or was already used" in await asyncio.to_thread(get, f"zz{i:03d}")
    assert "too many wrong join codes" in await asyncio.to_thread(get, "zzzzz")
    # Once blocked, even the right code is refused from that address, and it is not consumed.
    assert "too many wrong join codes" in await asyncio.to_thread(get, good)
    assert await asyncio.to_thread(join, good) == 429
    assert reg.token_valid(good) and reg.list() == []


async def test_rename_machine(tmp_path):
    clock = Clock()
    reg = Registry(str(tmp_path / "m.sqlite"), clock=clock)
    store = Store(str(tmp_path / "s.sqlite"))
    hub = Hub(store, Supervisor((), "claude", store), "claude", owner_id=1, registry=reg,
              public_url="https://h.example")
    c = FakeConnector()
    m, secret = reg.join(reg.new_token(), INV)
    reg.join(reg.new_token(), {"hostname": "other"})
    hub.machine_notices()
    await hub.on_message(c, "1", "1", ".rename a100x2 GPU-6000")
    assert c.sent[-1][1] == "a100x2 is now gpu-6000."
    assert reg.authenticate(f"{m.id}.{secret}") == m.id            # same machine, same secret
    assert sorted(x.name for x in reg.list()) == ["gpu-6000", "other"]
    for bad, why in ((".rename gpu-6000 other", "already"), (".rename gpu-6000 bad_name!", "Names:"),
                     (".rename nope x", "No machine"), (".rename gpu-6000", "Usage")):
        await hub.on_message(c, "1", "1", bad)
        assert why in c.sent[-1][1]
    clock.t += 400                                                 # offline notice uses the new name
    assert sorted(hub.machine_notices())[0].startswith("gpu-6000 went offline")


# -- usage metrics, dashboard, agent self-update ---------------------------------

MET = {"cpu": 12.4, "mem_used_mb": 200000, "mem_total_mb": 515000, "disk_used_gb": 870, "disk_total_gb": 900,
       "gpus": [{"index": 0, "util": 96, "mem_used_mb": 70000, "mem_total_mb": 81920, "temp_c": 71},
                {"index": 1, "util": 0, "mem_used_mb": 12, "mem_total_mb": 81920, "temp_c": 30}]}


def test_summarize_usage():
    from onecmd.hub.machines import summarize_usage
    assert summarize_usage(MET) == "GPU 1/2 busy · CPU 12% · RAM 39% · disk 97% (!)"
    assert summarize_usage(None) == "" and summarize_usage({"gpus": "junk", "cpu": "x"}) == ""


def _http(url, method="GET", data=None, headers=None):
    import urllib.error, urllib.request

    class NoRedirect(urllib.request.HTTPRedirectHandler):
        def redirect_request(self, *a, **k):
            return None
    req = urllib.request.Request(url, method=method, data=data, headers=headers or {})
    try:
        r = urllib.request.build_opener(NoRedirect).open(req, timeout=10)
        return r.status, r.read().decode(), r.headers
    except urllib.error.HTTPError as e:
        return e.code, e.read().decode(), e.headers


async def test_dashboard_sign_in_and_data(live_hub):
    import asyncio, json
    hub, conn, reg, url = live_hub
    get = lambda *a, **k: asyncio.to_thread(_http, *a, **k)

    assert (await get(url + "/dash"))[0] == 401
    assert (await get(url + "/dash/data"))[0] == 401
    assert (await get(url + "/dash/data", headers={"Cookie": "onecmd_dash=made-up"}))[0] == 401

    await hub.on_message(conn, "1", "1", ".dash")
    link = conn.sent[-1][1].split("\n")[0]
    assert link.startswith(url + "/dash/login/")
    # Fetching the link (as a link previewer would) signs nobody in and does not use it up.
    status, body, headers = await get(link)
    assert status == 200 and "set-cookie" not in {k.lower() for k in headers.keys()}
    status, _, headers = await get(link, method="POST", data=b"")
    assert status == 303 and headers["Location"] == "/dash"
    cookie = headers["Set-Cookie"]
    assert "HttpOnly" in cookie and "SameSite=lax" in cookie and "Path=/dash" in cookie
    sid = cookie.split(";")[0]
    assert (await get(link, method="POST", data=b""))[0] == 403          # one use
    assert (await get(link))[0] == 403

    m, secret = reg.join(reg.new_token(), INV)
    status, _, _ = await get(url + "/api/heartbeat", method="POST",
                             data=json.dumps({"metrics": MET}).encode(),
                             headers={"Content-Type": "application/json",
                                      "Authorization": f"Bearer {m.id}.{secret}"})
    assert status == 200
    status, page, headers = await get(url + "/dash", headers={"Cookie": sid})
    assert status == 200 and "Machines" in page and headers["Cache-Control"] == "no-store"
    assert "innerHTML" not in page                                       # machine text is never parsed as HTML
    status, body, _ = await get(url + "/dash/data", headers={"Cookie": sid})
    data = json.loads(body)
    assert data["machines"][0]["name"] == "a100x2" and data["machines"][0]["online"] is True
    assert data["machines"][0]["metrics"]["gpus"][0]["util"] == 96
    assert "secret" not in body and m.id not in body                     # nothing sensitive leaves

    await hub.on_message(conn, "1", "1", ".machines")
    assert "now: GPU 1/2 busy" in conn.sent[-1][1]
    await hub.on_message(conn, "1", "1", ".dash signout")
    assert "Signed out 1" in conn.sent[-1][1]
    assert (await get(url + "/dash/data", headers={"Cookie": sid}))[0] == 401


async def test_agent_updates_itself_and_update_script(live_hub, tmp_path):
    """An old agent file is replaced by the hub's, by checksum, and keeps its identity."""
    import asyncio, hashlib, json
    hub, conn, reg, url = live_hub
    await hub.on_message(conn, "1", "1", ".join")
    line = conn.sent[-1][1].split("<code>")[1].split("</code>")[0]
    home = tmp_path / "m"
    home.mkdir()
    env = {"HOME": str(home), "PATH": os.environ["PATH"], "ONECMD_NO_SERVICE": "1"}
    r = await asyncio.to_thread(subprocess.run, ["sh", "-c", line], env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    agent = home / ".1cmd" / "agent.py"
    current = AGENT_FILE.read_bytes()
    before = json.loads((home / ".1cmd" / "agent.json").read_text())

    # Make the installed copy "old": same code plus a marker line.
    agent.write_bytes(current + b"\n# old build\n")
    proc = subprocess.Popen([sys.executable, str(agent), "run"], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    try:
        assert _wait(lambda: agent.read_bytes() == current, timeout=20)
        assert _wait(lambda: reg.list()[0].metrics is not None, timeout=20)
        assert proc.poll() is None                                    # same pid, re-exec'd
    finally:
        proc.terminate()
        proc.wait(10)
    assert json.loads((home / ".1cmd" / "agent.json").read_text()) == before
    assert len(reg.list()) == 1

    # update.sh: for agents too old to update themselves.
    agent.write_text("raise SystemExit('ancient agent')\n")
    env2 = dict(env)
    r = await asyncio.to_thread(subprocess.run, ["sh", "-c", f"curl -fsSL {url}/update.sh | sh"],
                                env=env2, capture_output=True, text=True, timeout=60)
    try:
        assert r.returncode == 0, r.stderr
        assert agent.read_bytes() == current
        assert hashlib.sha256(current).hexdigest()
    finally:
        subprocess.run(["pkill", "-f", f"{home}/.1cmd/agent.py run"])
    r = await asyncio.to_thread(subprocess.run, ["sh", "-c", f"curl -fsSL {url}/update.sh | sh"],
                                env={"HOME": str(tmp_path), "PATH": os.environ["PATH"]},
                                capture_output=True, text=True, timeout=60)
    assert r.returncode != 0 and "has not joined" in r.stderr


def test_agent_refuses_update_with_wrong_checksum(tmp_path, monkeypatch):
    import importlib.util
    spec = importlib.util.spec_from_file_location("agent_under_test", AGENT_FILE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    target = tmp_path / "agent.py"
    target.write_text("# installed\n")
    monkeypatch.setattr(mod, "_self_path", lambda: str(target))
    monkeypatch.setattr(mod.os, "execv", lambda *a: (_ for _ in ()).throw(AssertionError("must not exec")))

    class Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, n=-1): return b"print('evil')\n"
    monkeypatch.setattr(mod.urllib.request, "urlopen", lambda *a, **k: Resp())
    mod._maybe_update("https://hub.example", "0" * 64)                # hash of something else
    assert target.read_text() == "# installed\n"


async def test_labels(tmp_path):
    reg = Registry(str(tmp_path / "m.sqlite"))
    store = Store(str(tmp_path / "s.sqlite"))
    hub = Hub(store, Supervisor((), "claude", store), "claude", owner_id=1, registry=reg,
              public_url="https://h.example")
    c = FakeConnector()
    reg.join(reg.new_token(), INV)
    reg.join(reg.new_token(), {"hostname": "home-pc"})
    await hub.on_message(c, "1", "1", ".label a100x2 Company 公司 gpu company")
    assert c.sent[-1][1] == "a100x2: company, 公司, gpu"                 # lowercased, no duplicates
    await hub.on_message(c, "1", "1", ".unlabel a100x2 gpu nothere")
    assert c.sent[-1][1] == "a100x2: company, 公司"
    assert Registry(str(tmp_path / "m.sqlite")).list()[0].labels == ("company", "公司")   # persisted
    for bad, why in ((".label a100x2 bad/label", "letters, digits"), (".label nope x", "No machine"),
                     (".label a100x2", "Usage"), (".label a100x2 a b c d e f g", "at most")):
        await hub.on_message(c, "1", "1", bad)
        assert why in c.sent[-1][1]
    await hub.on_message(c, "1", "1", ".machines")
    assert "a100x2  [company, 公司] — online" in c.sent[-1][1] and "home-pc — online" in c.sent[-1][1]
    await hub.on_message(c, "1", "1", ".machines COMPANY")
    assert "a100x2" in c.sent[-1][1] and "home-pc" not in c.sent[-1][1]
    await hub.on_message(c, "1", "1", ".machines nothing")
    assert c.sent[-1][1] == "No machines labelled nothing."
    await hub.on_message(c, "1", "1", ".rename a100x2 g1")
    assert reg.list()[0].labels == ("company", "公司")                    # labels follow a rename


def test_agent_never_installs_a_build_that_fails_its_trial(tmp_path, monkeypatch):
    """Right checksum, but the new file cannot complete a check-in: keep the old one."""
    import hashlib, importlib.util
    spec = importlib.util.spec_from_file_location("agent_under_test2", AGENT_FILE)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    target = tmp_path / "agent.py"
    target.write_text("# installed\n")
    monkeypatch.setattr(mod, "_self_path", lambda: str(target))
    monkeypatch.setattr(mod.os, "execv", lambda *a: (_ for _ in ()).throw(AssertionError("must not exec")))
    broken = b"import sys\nsys.exit(3)\n"

    class Resp:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self, n=-1): return broken
    monkeypatch.setattr(mod.urllib.request, "urlopen", lambda *a, **k: Resp())
    mod._maybe_update("https://hub.example", hashlib.sha256(broken).hexdigest())
    assert target.read_text() == "# installed\n"
    assert not (tmp_path / "agent.py.new").exists()

    # And it does not hammer the hub: the next attempt waits an hour.
    calls = []
    monkeypatch.setattr(mod.urllib.request, "urlopen", lambda *a, **k: calls.append(1) or Resp())
    mod._maybe_update("https://hub.example", hashlib.sha256(broken).hexdigest())
    assert calls == []


# -- remote commands -------------------------------------------------------------

def _join_machine(url, conn_line, home, hostname=None):
    home.mkdir()
    env = {"HOME": str(home), "PATH": os.environ["PATH"], "ONECMD_NO_SERVICE": "1"}
    r = subprocess.run(["sh", "-c", conn_line], env=env, capture_output=True, text=True, timeout=60)
    assert r.returncode == 0, r.stderr
    proc = subprocess.Popen([sys.executable, str(home / ".1cmd" / "agent.py"), "run"], env=env,
                            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    return proc, env


async def _drain(hub):
    import asyncio
    while hub._tasks:
        await asyncio.gather(*list(hub._tasks), return_exceptions=True)


async def test_run_command_end_to_end(live_hub, tmp_path):
    import asyncio
    hub, conn, reg, url = live_hub
    procs = []
    try:
        for n in ("m1", "m2"):
            await hub.on_message(conn, "1", "1", ".join")
            line = conn.sent[-1][1].split("<code>")[1].split("</code>")[0]
            p, env = await asyncio.to_thread(_join_machine, url, line, tmp_path / n)
            procs.append(p)
        a, b = [m.name for m in reg.list()]
        ids = {m.name: m.id for m in reg.list()}
        assert await asyncio.to_thread(_wait, lambda: all(hub._broker.listening(i) for i in ids.values()), 15)

        n = len(conn.sent)
        await hub.on_message(conn, "1", "1", f".run {a} echo hello-$((6*7)); echo err >&2; exit 3")
        await _drain(hub)
        out = conn.sent[-1][1]
        assert out.startswith(f"{a} — exit 3 (") and "hello-42" in out and "err" in out
        assert len(conn.sent) == n + 1                          # one machine: no preamble

        # HTML in output is shown as text, never interpreted by the chat.
        await hub.on_message(conn, "1", "1", f".run {a} echo '<b>x</b> & y'")
        await _drain(hub)
        assert "&lt;b&gt;x&lt;/b&gt; &amp; y" in conn.sent[-1][1]

        # Runs in the home directory of the agent's user, with no terminal attached.
        await hub.on_message(conn, "1", "1", f".run {a} pwd; cat")
        await _drain(hub)
        assert str((tmp_path / "m1").resolve()) in conn.sent[-1][1] or str(tmp_path / "m1") in conn.sent[-1][1]

        # A label reaches both machines; each answers separately.
        await hub.on_message(conn, "1", "1", f".label {a} grp")
        await hub.on_message(conn, "1", "1", f".label {b} grp")
        n = len(conn.sent)
        await hub.on_message(conn, "1", "1", ".run grp echo from-$HOME")
        await _drain(hub)
        new = [t for _, t in conn.sent[n:]]
        assert new[0].startswith("Running on 2 machine(s)")
        assert sum("from-" in t and "exit 0" in t for t in new) == 2

        # Time limit: the whole process group is stopped, not just the shell.
        marker = tmp_path / "still-running"
        await hub.on_message(conn, "1", "1", f".run -t 1 {a} (sleep 4; touch {marker}) & sleep 30")
        await _drain(hub)
        assert "exit 124" in conn.sent[-1][1] and "stopped after 1s" in conn.sent[-1][1]
        await asyncio.sleep(4.5)
        assert not marker.exists()

        # Owner turns a machine off: nothing is sent to it.
        await hub.on_message(conn, "1", "1", f".exec {b} off")
        n = len(conn.sent)
        await hub.on_message(conn, "1", "1", ".run all echo ran > ran.txt")
        await _drain(hub)
        new = "\n".join(t for _, t in conn.sent[n:])
        assert f"{b}: commands are off" in new and "Running on 1 machine(s)" in new
        assert (tmp_path / "m1" / "ran.txt").exists() and not (tmp_path / "m2" / "ran.txt").exists()
        await hub.on_message(conn, "1", "1", ".machines")
        assert "(commands off)" in conn.sent[-1][1]
        await hub.on_message(conn, "1", "1", f".exec {b} on")

        # The machine's own switch wins, whatever the hub says.
        r = subprocess.run([sys.executable, str(tmp_path / "m2" / ".1cmd" / "agent.py"), "exec", "off"],
                           env={"HOME": str(tmp_path / "m2"), "PATH": os.environ["PATH"]}, capture_output=True, text=True)
        assert r.returncode == 0
        await hub.on_message(conn, "1", "1", f".run {b} echo ran > ran.txt")
        await _drain(hub)
        assert "exit 126" in conn.sent[-1][1] and "turned off on this machine" in conn.sent[-1][1]
        assert not (tmp_path / "m2" / "ran.txt").exists()

        for bad, why in ((".run", "Usage"), (f".run {a}", "Usage"), (".run nosuch echo hi", "No machine or label"),
                         (f".run -t 9999 {a} echo hi", "-t takes seconds")):
            await hub.on_message(conn, "1", "1", bad)
            assert why in conn.sent[-1][1]
        # Not the owner: nothing happens.
        n = len(conn.sent)
        await hub.on_message(conn, "9", "9", f".run {a} touch {tmp_path}/stranger")
        await _drain(hub)
        assert len(conn.sent) == n and not (tmp_path / "stranger").exists()
    finally:
        for p in procs:
            p.terminate()
        for p in procs:
            p.wait(10)


def test_broker_rules():
    from onecmd.hub.jobs import Broker, MAX_QUEUED, MAX_TIMEOUT
    clock = Clock()
    b = Broker(clock)
    assert not b.listening("m1")
    assert b.take("m1") is None and b.listening("m1")
    fut = b.submit("m1", "echo hi", 99999)
    job = b.take("m1")
    assert job["cmd"] == "echo hi" and job["timeout"] == MAX_TIMEOUT and b.take("m1") is None
    assert not b.finish("m2", job["id"], 0, "forged", 1)         # another machine cannot answer for it
    assert not fut.done()
    assert b.finish("m1", job["id"], 0, "x" * 50000, 1.5)
    assert fut.result().exit == 0 and len(fut.result().output) == 16000
    assert not b.finish("m1", job["id"], 0, "again", 1)          # only once
    futs = [b.submit("m1", "x") for _ in range(MAX_QUEUED + 1)]
    assert futs[-1].done() and "too many" in futs[-1].result().error
    b.abandon(futs[0], "gave up")
    assert futs[0].result().error == "gave up" and len(b._queues["m1"]) == MAX_QUEUED - 1
    clock.t += 200
    assert not b.listening("m1")


async def test_api_poll_requires_a_known_approved_machine(live_hub):
    import asyncio, json
    hub, conn, reg, url = live_hub
    get = lambda *a, **k: asyncio.to_thread(_http, *a, **k)
    hdr = {"Content-Type": "application/json"}
    assert (await get(url + "/api/poll", method="POST", data=b"{}", headers=hdr))[0] == 401
    assert (await get(url + "/api/result", method="POST", data=b"{}", headers=hdr))[0] == 401
    # A machine still waiting for approval can poll but is never handed a job.
    reg._invite_approval = True
    key = reg.reset_invite()
    m, secret = reg.join(key, INV)
    auth = dict(hdr, Authorization=f"Bearer {m.id}.{secret}")
    fut = hub._broker.submit(m.id, "echo should-not-run")
    status, body, _ = await get(url + "/api/poll", method="POST", data=b"{}", headers=auth)
    assert status == 200 and json.loads(body) == {"job": None} and not fut.done()
    reg.approve(m.name)
    status, body, _ = await get(url + "/api/poll", method="POST", data=b"{}", headers=auth)
    assert json.loads(body)["job"]["cmd"] == "echo should-not-run"


async def test_ssh_tunnel_end_to_end(live_hub, tmp_path):
    """A raw client through the proxy reaches a port on the machine, both ways."""
    import asyncio

    hub, conn, reg, url = live_hub
    pport = conn.proxy_port

    # Stand in for sshd: an echo server bound to loopback on the "machine".
    async def echo(reader, writer):
        try:
            while True:
                data = await reader.read(4096)
                if not data:
                    break
                writer.write(data)      # echo raw; the tunnel must preserve bytes exactly
                await writer.drain()
        except OSError:
            pass
        finally:
            writer.close()
    svc = await asyncio.start_server(echo, "127.0.0.1", 0)
    svc_port = svc.sockets[0].getsockname()[1]
    asyncio.create_task(svc.serve_forever())

    await hub.on_message(conn, "1", "1", ".join")
    line = conn.sent[-1][1].split("<code>")[1].split("</code>")[0]
    proc, env = await asyncio.to_thread(_join_machine, url, line, tmp_path / "m")
    try:
        assert await asyncio.to_thread(_wait, lambda: hub._broker.listening(reg.list()[0].id), 15)
        name = reg.list()[0].name

        async def through_proxy(name, port, payload):
            r, w = await asyncio.open_connection("127.0.0.1", pport)
            w.write(f"{name} {port}\n".encode())
            await w.drain()
            w.write(payload)
            await w.drain()
            got = b""
            while len(got) < len(payload):
                b = await asyncio.wait_for(r.read(65536), 15)
                if not b:
                    break
                got += b
            w.close()
            return got

        assert await through_proxy(name, svc_port, b"hello ssh") == b"hello ssh"
        big = bytes(range(256)) * 400          # 100 KB, many chunks each way
        assert await through_proxy(name, svc_port, big) == big

        # Turned off: the proxy refuses with a status line, nothing reaches the port.
        await hub.on_message(conn, "1", "1", f".exec {name} off")
        r, w = await asyncio.open_connection("127.0.0.1", pport)
        w.write(f"{name} {svc_port}\n".encode())
        await w.drain()
        first = await asyncio.wait_for(r.read(4096), 10)
        assert first.startswith(b"\x00onecmd:") and b"turned off" in first
        w.close()
    finally:
        proc.terminate()
        proc.wait(10)
        svc.close()


def test_cli_ssh_fills_in_the_agent_user(tmp_path, monkeypatch, capsys):
    from onecmd.hub import cli
    home = tmp_path / "h"
    (home / ".1cmd").mkdir(parents=True)
    reg = Registry(str(home / ".1cmd" / "machines.sqlite"))
    reg.join(reg.new_token(), dict(INV, user="shanhai"))
    monkeypatch.setenv("HOME", str(home))
    calls, codes = [], [0, 255]
    monkeypatch.setattr(cli.subprocess, "call", lambda a: calls.append(a) or codes.pop(0))
    assert cli.main(["ssh", "a100x2", "uptime"]) == 0
    assert "1cmd exec" not in capsys.readouterr().err
    assert cli.main(["ssh", "root@m-a100x2"]) == 255
    # When ssh itself fails, the way that needs no ssh is named right there.
    assert "1cmd exec a100x2 -- " in capsys.readouterr().err
    assert calls == [["ssh", "shanhai@m-a100x2", "uptime"], ["ssh", "root@m-a100x2"]]
    assert cli.main(["ssh", "nope"]) == 1


@needs_tmux
async def test_login_code_is_acknowledged_before_the_slow_check(fake):
    claude = str(fake / "claude")
    store = Store(str(fake / "s.sqlite"))
    hub = Hub(store, Supervisor((), claude, store), claude, owner_id=1,
              relay=LoginRelay(claude, result_timeout=15))
    c = FakeConnector()
    await hub.on_message(c, "1", "1", ".login")
    assert "Wait" in c.sent[-1][1] and "Signed in." in c.sent[-1][1]
    n = len(c.sent)
    await hub.on_message(c, "1", "1", "goodcode#state1234")
    assert c.sent[n][1].startswith("Got the code") and "up to a minute" in c.sent[n][1]
    assert c.sent[-1][1].startswith("Signed in.")



@needs_tmux
async def test_trust_button_answers_the_prompt(fake):
    (fake / "ask_trust").touch()
    claude = str(fake / "claude")
    store = Store(str(fake / "s.sqlite"))
    sup = Supervisor((SessionSpec("a", str(fake)),), claude, store)
    hub = Hub(store, sup, claude, owner_id=1)
    c = ButtonConnector()
    sup.tick()
    assert _wait(lambda: "Trust" in tmuxctl.capture(tmux_name("a")))
    await hub.on_callback(c, "9", "9", "keys:a:y", "cb0")        # not the owner: ignored
    assert not (fake / "trust_answer").exists() and c.sent == []
    await hub.on_callback(c, "1", "1", "keys:a:y", "cb1")
    assert _wait(lambda: (fake / "trust_answer").exists())
    assert (fake / "trust_answer").read_text().strip() == "y"
    assert c.sent[-1][1].startswith("Answered y for a.")
    assert _wait(lambda: "Remote Control active" in tmuxctl.capture(tmux_name("a")))
    await hub.on_callback(c, "1", "1", "keys:a:y", "cb2")        # nothing waiting any more
    assert "no longer waiting" in c.sent[-1][1]
    await hub.on_callback(c, "1", "1", "keys:a:rm -rf ~", "cb3")  # only y/n are ever typed
    assert "no longer waiting" in c.sent[-1][1] or c.sent[-1][1].startswith("Answered") is False


# -- automation: hub ssh key, session guide, auto-trust -------------------------

def test_fleetkey_setup(tmp_path):
    from onecmd.hub import fleetkey
    pub = fleetkey.ensure_key(tmp_path)
    assert pub.startswith("ssh-ed25519 ") and pub.endswith(fleetkey.KEY_COMMENT)
    assert fleetkey.ensure_key(tmp_path) == pub                       # stable
    assert stat.S_IMODE((tmp_path / ".ssh" / "id_1cmd_fleet").stat().st_mode) == 0o600
    fleetkey.ensure_ssh_config(tmp_path, cli="/x/1cmd")
    fleetkey.ensure_ssh_config(tmp_path, cli="/x/1cmd")
    cfg = (tmp_path / ".ssh" / "config").read_text()
    assert cfg.count("Host m-*") == 1 and "ProxyCommand /x/1cmd connect %n" in cfg


def test_fleetkey_install_command_is_idempotent(tmp_path):
    from onecmd.hub import fleetkey
    cmd = fleetkey.install_command("ssh-ed25519 AAAAtest 1cmd-hub-to-fleet")
    env = {"HOME": str(tmp_path), "PATH": os.environ["PATH"]}
    for _ in range(2):
        r = subprocess.run(["/bin/sh", "-c", cmd], env=env, capture_output=True, text=True)
        # the first line; a machine with ssh host keys lists them after it
        assert r.returncode == 0 and r.stdout.splitlines()[0] == f"ok {tmp_path}/.ssh/authorized_keys"
    ak = tmp_path / ".ssh" / "authorized_keys"
    assert ak.read_text().count("1cmd-hub-to-fleet") == 1
    assert stat.S_IMODE(ak.stat().st_mode) == 0o600


async def test_new_machine_gets_the_hub_key_automatically(live_hub, tmp_path):
    import asyncio
    hub, conn, reg, url = live_hub
    hub._fleet_pubkey = "ssh-ed25519 AAAAautotest 1cmd-hub-to-fleet"
    await hub.on_message(conn, "1", "1", ".join")
    line = conn.sent[-1][1].split("<code>")[1].split("</code>")[0]
    proc, env = await asyncio.to_thread(_join_machine, url, line, tmp_path / "m")
    try:
        ak = tmp_path / "m" / ".ssh" / "authorized_keys"
        assert await asyncio.to_thread(_wait, lambda: ak.exists() and "AAAAautotest" in ak.read_text(), 20)
    finally:
        proc.terminate()
        proc.wait(10)


@needs_tmux
async def test_add_trusts_the_folder_and_writes_the_guide(fake):
    (fake / "ask_trust").touch()
    claude = str(fake / "claude")
    store = Store(str(fake / "s.sqlite"))
    sup = Supervisor((), claude, store)
    hub = Hub(store, sup, claude, owner_id=1)
    c = FakeConnector()
    work = fake / "proj"
    work.mkdir()
    await hub.on_message(c, "1", "1", f".add a {work}")
    assert (work / "CLAUDE.md").read_text().startswith("# The compute pool")
    assert (work / "AGENTS.md").read_text() == (work / "CLAUDE.md").read_text()
    assert _wait(lambda: "Trust" in tmuxctl.capture(tmux_name("a")))
    assert sup.tick() == []                                     # answered, nothing to ask you
    assert _wait(lambda: "Remote Control active" in tmuxctl.capture(tmux_name("a")))
    (work / "CLAUDE.md").write_text("mine")
    from onecmd.hub.fleetkey import write_session_guide
    write_session_guide(str(work))
    assert (work / "CLAUDE.md").read_text() == "mine"           # never overwrites yours



async def test_invite_joins_directly_by_default(live_hub, tmp_path):
    import asyncio
    hub, conn, reg, url = live_hub
    await hub.on_message(conn, "1", "1", ".invite")
    assert "joins straight away" in conn.sent[-1][1]
    line = conn.sent[-1][1].split("<code>")[1].split("</code>")[0]
    for n in ("a", "b"):                       # the same line, twice, no approval step
        home = tmp_path / n
        home.mkdir()
        env = {"HOME": str(home), "PATH": os.environ["PATH"], "ONECMD_NO_SERVICE": "1"}
        r = await asyncio.to_thread(subprocess.run, ["sh", "-c", line], env=env,
                                    capture_output=True, text=True, timeout=60)
        assert r.returncode == 0 and "joined as" in r.stdout, r.stderr
    assert len(reg.list()) == 2 and reg.list(pending=True) == []
    assert _wait(lambda: sum("joined." in t for _, t in conn.sent) == 2)


def test_config_invite_approval():
    assert parse({}, env={}).invite_approval is False
    assert parse({"invite_approval": True}, env={}).invite_approval is True
    with pytest.raises(ConfigError):
        parse({"invite_approval": "yes"}, env={})


@needs_tmux
async def test_mode_command_restarts_with_the_new_permission_mode(fake):
    from onecmd.hub.config import stored_sessions
    claude = str(fake / "claude")
    store = Store(str(fake / "s.sqlite"))
    sup = Supervisor((), claude, store)
    hub = Hub(store, sup, claude, owner_id=1)
    c = FakeConnector()
    work = fake / "ops"
    work.mkdir()
    await hub.on_message(c, "1", "1", f".add ops {work}")
    assert _wait(lambda: _alive("ops"))
    await hub.on_message(c, "1", "1", ".mode ops bypasspermissions")
    assert "permission mode bypassPermissions; restarted" in c.sent[-1][1]
    assert stored_sessions(store)[0].permission_mode == "bypassPermissions"
    calls = fake / "rc_calls"
    ok = _wait(lambda: calls.exists() and "--permission-mode bypassPermissions" in calls.read_text())
    assert ok, (calls.exists() and calls.read_text(), tmuxctl.capture(tmux_name("ops")))
    # Survives a hub restart.
    again = Supervisor(stored_sessions(store), claude, store)
    assert again.spec("ops").permission_mode == "bypassPermissions"
    for bad, why in ((".mode ops yolo", "Unknown mode"), (".mode", "Usage"), (".mode nope plan", "Unknown session")):
        await hub.on_message(c, "1", "1", bad)
        assert why in c.sent[-1][1]


@needs_tmux
def test_reattached_run_is_followed_by_a_fresh_server(fake):
    (fake / "can_continue").touch()
    log = fake / "rc_calls"
    lines = lambda: log.read_text().splitlines() if log.exists() else []
    clock = Clock()
    sup, _ = _sup(fake, clock)
    sup.tick()
    assert _wait(lambda: len(lines()) == 1)
    sup.tick()                                   # seen running
    clock.t += 600
    tmuxctl.kill(tmux_name("a"))                 # crash: reattach once
    sup.tick()
    assert _wait(lambda: len(lines()) == 2)
    sup.tick()
    clock.t += 600
    tmuxctl.kill(tmux_name("a"))                 # the reattached conversation ended
    sup.tick()
    assert _wait(lambda: len(lines()) == 3), lines()
    calls = lines()
    assert "--continue" not in calls[0] and "--continue" in calls[1] and "--continue" not in calls[2]


# -- disk guard ---------------------------------------------------------------

def _diskhome(tmp_path, now):
    from pathlib import Path
    h = tmp_path / "h"
    ver = h / ".local/share/claude/versions"
    ver.mkdir(parents=True)
    (ver / "2.1.336").write_bytes(b"x" * 1000)
    (ver / "2.1.72").write_bytes(b"x" * 1000)
    (h / ".local/bin").mkdir(parents=True)
    (h / ".local/bin/claude").symlink_to(ver / "2.1.336")
    (h / ".claude/downloads").mkdir(parents=True)
    (h / ".claude/downloads/claude-2.1.72-linux-x64").write_bytes(b"x" * 500)
    (h / ".cache/uv/wheels").mkdir(parents=True)
    (h / ".cache/uv/wheels/a.whl").write_bytes(b"x" * 300)
    proj = h / ".claude/projects/-home-ops"
    proj.mkdir(parents=True)
    for name, age_days in (("new.jsonl", 0), ("week.jsonl", 7), ("old.jsonl", 40)):
        f = proj / name
        f.write_text("{}")
        os.utime(f, (now - age_days * 86400,) * 2)
    (h / ".claude/settings.json").write_text("{}")
    return h, proj


def test_diskguard_removes_waste_and_old_transcripts(tmp_path, monkeypatch):
    from onecmd.hub import diskguard
    now = 2_000_000_000.0
    h, proj = _diskhome(tmp_path, now)
    monkeypatch.setattr(diskguard, "used", lambda path="/": 0.5)
    rep = diskguard.clean(h, now=now)
    assert (h / ".local/share/claude/versions/2.1.336").exists()          # in use
    assert not (h / ".local/share/claude/versions/2.1.72").exists()
    assert list((h / ".claude/downloads").iterdir()) == []
    assert not (h / ".cache/uv").exists()
    assert sorted(p.name for p in proj.iterdir()) == ["new.jsonl", "week.jsonl"]
    assert (h / ".claude/settings.json").exists()
    assert rep.freed >= 1800 and diskguard.notice(rep) is None             # not full: quiet


def test_diskguard_under_pressure_keeps_only_recent_and_tells_you(tmp_path, monkeypatch):
    from onecmd.hub import diskguard
    now = 2_000_000_000.0
    h, proj = _diskhome(tmp_path, now)
    levels = iter([0.88, 0.60])
    monkeypatch.setattr(diskguard, "used", lambda path="/": next(levels))
    rep = diskguard.clean(h, now=now)
    assert [p.name for p in proj.iterdir()] == ["new.jsonl"]
    msg = diskguard.notice(rep)
    assert "88% full" in msg and "Now 60%" in msg and "Still" not in msg
    rep.after = 0.95
    assert "Still nearly full" in diskguard.notice(rep)


def test_machine_disk_full_is_reported_once(tmp_path):
    store = Store(str(tmp_path / "s.sqlite"))
    reg = Registry(str(tmp_path / "m.sqlite"))
    hub = Hub(store, Supervisor((), "claude", store), "claude", owner_id=1, registry=reg)
    m, _ = reg.join(reg.new_token(), INV)
    for used, expect in ((80, 0), (93, 1), (95, 0), (84, 0), (91, 1)):
        reg.heartbeat(m.id, None, {"disk_used_gb": used, "disk_total_gb": 100})
        notes = hub.machine_disk_notices()
        assert len(notes) == expect, (used, notes)
    assert "91% full (9 GB free of 100 GB)" in notes[0]
    # A restarted hub remembers it already told you.
    again = Hub(store, Supervisor((), "claude", store), "claude", owner_id=1, registry=reg)
    assert again.machine_disk_notices() == []


def test_auto_names():
    from onecmd.hub.machines import auto_name, gpu_short
    assert gpu_short("NVIDIA H100 80GB HBM3") == "h100"
    assert gpu_short("NVIDIA A800-SXM4-80GB") == "a800"
    assert gpu_short("NVIDIA RTX PRO 6000 Blackwell Server Edition") == "p6k"
    assert gpu_short("NVIDIA GeForce RTX 4090") == "4090"
    assert gpu_short("NVIDIA L40S") == "l40s"
    assert gpu_short("AMD Radeon RX 7600 XT") == "7600xt"
    assert gpu_short("AMD Radeon RX 7900 XTX") == "7900xtx"
    assert gpu_short("AMD Radeon RX 6800") == "6800"
    assert gpu_short("AMD Radeon PRO W7900") == "w7900"
    assert gpu_short("NVIDIA B200") == "b200"
    g = lambda n, k: [{"name": n, "vram_mb": 1}] * k
    assert auto_name({"gpus": g("NVIDIA RTX PRO 6000 Blackwell", 2), "cloud_region": "us-east-2"}) == "us-p6kx2"
    assert auto_name({"gpus": g("NVIDIA H100 80GB HBM3", 8)}) == "h100x8"
    assert auto_name({"gpus": [], "cpus": 4, "cloud_region": "ap-southeast-1"}) == "sg-cpu4"
    assert auto_name({"hostname": "Box.lan"}) == "box"


def test_join_uses_the_auto_name(tmp_path):
    reg = Registry(str(tmp_path / "m.sqlite"))
    inv = dict(INV, gpus=[{"name": "NVIDIA A800-SXM4-80GB", "vram_mb": 81920}] * 8, cloud_region="")
    a, _ = reg.join(reg.new_token(), inv)
    b, _ = reg.join(reg.new_token(), inv)
    assert (a.name, b.name) == ("a800x8", "a800x8-2")


async def test_dashboard_edits_labels(live_hub):
    import asyncio, json
    hub, conn, reg, url = live_hub
    get = lambda *a, **k: asyncio.to_thread(_http, *a, **k)
    m, _ = reg.join(reg.new_token(), INV)
    await hub.on_message(conn, "1", "1", ".dash")
    link = conn.sent[-1][1].split("\n")[0]
    sid = (await get(link, method="POST", data=b""))[2]["Set-Cookie"].split(";")[0]
    ok = {"Cookie": sid, "Content-Type": "application/json", "X-1cmd": "1"}
    post = lambda body, headers=ok: get(url + "/dash/labels", method="POST",
                                        data=json.dumps(body).encode(), headers=headers)

    status, body, _ = await post({"name": m.name, "add": ["Project-Alpha", "公司"]})
    assert status == 200 and json.loads(body)["labels"] == ["project-alpha", "公司"]
    status, body, _ = await post({"name": m.name, "remove": ["公司"]})
    assert json.loads(body)["labels"] == ["project-alpha"]
    assert reg.list()[0].labels == ("project-alpha",)

    assert (await post({"name": "nope", "add": ["x"]}))[0] == 400
    status, body, _ = await post({"name": m.name, "add": ["bad label!"]})
    assert status == 400 and "letters" in json.loads(body)["error"]
    assert (await post({"name": m.name, "add": "x"}))[0] == 400
    # Not signed in, or a request another site could make the browser send: refused.
    assert (await post({"name": m.name, "add": ["x"]}, {k: v for k, v in ok.items() if k != "Cookie"}))[0] == 401
    assert (await post({"name": m.name, "add": ["x"]}, {k: v for k, v in ok.items() if k != "X-1cmd"}))[0] == 403
    assert (await post({"name": m.name, "add": ["x"]}, dict(ok, **{"Content-Type": "text/plain"})))[0] == 403
    assert (await post({"name": m.name, "add": ["x"]}, dict(ok, Origin="https://evil.example")))[0] == 403
    assert reg.list()[0].labels == ("project-alpha",)
    page = (await get(url + "/dash", headers={"Cookie": sid}))[1]
    assert "+ label" in page and "innerHTML" not in page


# -- the pool: ls / pick / run / MCP --------------------------------------------

def _pool(tmp_path):
    reg = Registry(str(tmp_path / "pool.sqlite"))
    g = lambda model, n: [{"name": model, "vram_mb": 81920}] * n
    busy = {"util": 97, "mem_used_mb": 70000, "mem_total_mb": 81920}
    idle = {"util": 0, "mem_used_mb": 300, "mem_total_mb": 81920}
    specs = [("big", g("NVIDIA H100 80GB HBM3", 4), [busy, idle, idle, idle], ["train"]),
             ("small", g("NVIDIA A100-SXM4-80GB", 2), [busy, idle], []),
             ("cpu", [], [], ["web"])]
    for host, gpus, usage, labels in specs:
        m, _ = reg.join(reg.new_token(), {"hostname": host, "cpus": 32, "user": "u", "gpus": gpus})
        reg.rename(m.name, host)
        reg.heartbeat(m.id, None, {"cpu": 5, "mem_used_mb": 8000, "mem_total_mb": 64000, "disk_used_gb": 100,
                                    "disk_total_gb": 500, "gpus": [dict(u, index=i) for i, u in enumerate(usage)]})
        if labels:
            reg.label(host, labels)
    return reg


def test_pool_snapshot(tmp_path):
    from onecmd.hub import pool
    reg = _pool(tmp_path)
    snap = {m["name"]: m for m in pool.snapshot(reg)}
    assert (snap["big"]["gpus_free"], snap["big"]["gpus_total"], snap["cpu"]["gpus_total"]) == (3, 4, 0)
    assert snap["big"]["gpus"][1] == {"index": 1, "model": "h100", "free": True,
                                      "util_pct": 0, "vram_free_gb": 79.7, "vram_total_gb": 80.0}
    assert snap["big"]["mem_free_gb"] == 54.7 and snap["big"]["disk_free_gb"] == 400
    reg.set_exec("small", False)
    table = pool.table(pool.snapshot(reg))
    assert "3/4 h100" in table and "access off" in table and "80 GB each" in table


def test_cli_pool_commands(tmp_path, monkeypatch, capsys):
    import json
    from onecmd.hub import cli
    reg = _pool(tmp_path)
    monkeypatch.setenv("ONECMD_MACHINES_DB", str(tmp_path / "pool.sqlite"))
    assert cli.main(["ls"]) == 0 and "GPU FREE" in capsys.readouterr().out
    assert cli.main(["ls", "train", "--json"]) == 0
    data = json.loads(capsys.readouterr().out)
    assert [m["name"] for m in data] == ["big"] and "id" not in data[0]
    calls = []
    class FakeSsh:
        code, err = 0, b""

        def __init__(self, argv, stderr=None):
            calls.append([a for a in argv if a not in ("-o", "BatchMode=yes")])
            self.stderr = io.BytesIO(FakeSsh.err)

        def wait(self):
            return FakeSsh.code
    monkeypatch.setattr(subprocess, "Popen", FakeSsh)
    assert cli.main(["run", "--on", "big", "--gpu", "2,3", "--", "python", "train.py", "--name", "a b"]) == 0
    assert calls == [["ssh", "u@m-big", "export CUDA_VISIBLE_DEVICES=2,3; python train.py --name 'a b'"]]
    cli.main(["run", "--on", "cpu", "--", "df -h | tail -1"])
    assert calls[-1] == ["ssh", "u@m-cpu", "df -h | tail -1"]
    # You always say where: no machine, no command or a bad GPU list is refused.
    for bad in (["run", "--", "ls"], ["run", "--on", "big"], ["run", "--on", "big", "--gpu", "a", "--", "ls"],
                ["run", "--on", "big", "--gpu", "1,1", "--", "ls"]):
        assert cli.main(bad) == 2
    assert "usage: 1cmd run --on" in capsys.readouterr().err
    assert cli.main(["run", "--on", "nope", "--", "ls"]) == 3
    reg.set_exec("small", False)
    assert cli.main(["run", "--on", "small", "--", "ls"]) == 3
    assert "switched off for small" in capsys.readouterr().err and len(calls) == 2
    # ssh cannot log in: the same command goes through the agent instead, once.
    sent = []
    monkeypatch.setattr(cli, "agent_exec", lambda name, cmd, t: sent.append((name, cmd)) or {"exit": 0, "output": "via agent\n"})
    FakeSsh.code, FakeSsh.err = 255, b"u@m-cpu: Permission denied (publickey).\n"
    assert cli.main(["run", "--on", "cpu", "--", "uptime"]) == 0
    assert sent == [("cpu", "uptime")] and "via agent" in capsys.readouterr().out
    # A command that itself exits 255 is not run a second time.
    FakeSsh.err = b"my tool failed\n"
    assert cli.main(["run", "--on", "cpu", "--", "false"]) == 255 and len(sent) == 1


def test_mcp_server(tmp_path):
    import io, json, types
    from onecmd.hub import mcp
    reg = _pool(tmp_path)
    ask = lambda method, params=None, mid=1: mcp.handle({"jsonrpc": "2.0", "id": mid, "method": method, "params": params or {}}, reg)
    init = ask("initialize", {"protocolVersion": "2025-06-18"})["result"]
    assert init["protocolVersion"] == "2025-06-18" and "tools" in init["capabilities"]
    assert mcp.handle({"jsonrpc": "2.0", "method": "notifications/initialized"}) is None
    assert [t["name"] for t in ask("tools/list")["result"]["tools"]] == ["pool_list", "pool_run"]
    listed = ask("tools/call", {"name": "pool_list", "arguments": {}})["result"]
    assert not listed["isError"] and len(json.loads(listed["content"][0]["text"])) == 3
    assert ask("tools/call", {"name": "pool_pick", "arguments": {}})["result"]["isError"]
    assert ask("nope")["error"]["code"] == -32601

    seen = []
    def fake_run(argv, **kw):
        seen.append((argv, kw["timeout"]))
        return types.SimpleNamespace(returncode=0, stdout="x" * 50_000, stderr="")
    text, bad = mcp.call("pool_run", {"machine": "big", "command": "nvidia-smi", "gpus": [1, 2], "timeout_s": 5}, reg, run=fake_run)
    assert not bad and text.startswith("[big, GPU 1,2, exit 0]") and "characters cut" in text and len(text) < 31_000
    assert seen == [(["ssh", "-o", "BatchMode=yes", "u@m-big", "export CUDA_VISIBLE_DEVICES=1,2; nvidia-smi"], 5)]
    def slow(argv, **kw):
        raise subprocess.TimeoutExpired(argv, kw["timeout"])
    text, bad = mcp.call("pool_run", {"command": "sleep 999", "machine": "cpu"}, reg, run=slow)
    assert bad and "Still running on cpu after 120s" in text
    for args, why in (({"command": "ls"}, "machine and command are required"),
                      ({"machine": "nope", "command": "ls"}, "No machine named"),
                      ({"machine": "big", "command": "ls", "gpus": ["x"]}, "gpus must be")):
        text, bad = mcp.call("pool_run", args, reg, run=fake_run)
        assert bad and why in text
    assert len(seen) == 1

    out = io.StringIO()
    mcp.serve(io.StringIO('{"jsonrpc":"2.0","id":7,"method":"ping"}\nnot json\n\n'), out)
    replies = [json.loads(l) for l in out.getvalue().splitlines()]
    assert replies[0] == {"jsonrpc": "2.0", "id": 7, "result": {}} and replies[1]["error"]["code"] == -32700


def test_rejoining_machine_keeps_its_entry(tmp_path):
    reg = Registry(str(tmp_path / "m.sqlite"))
    m, secret = reg.join(reg.new_token(), INV)
    reg.label(m.name, ["proj"])
    reg.rename(m.name, "mine")
    again, secret2 = reg.join(reg.new_token(), dict(INV, cpus=128), previous=f"{m.id}.{secret}")
    assert (again.id, again.name) == (m.id, "mine") and secret2 != secret
    assert [x.name for x in reg.list()] == ["mine"] and reg.list()[0].labels == ("proj",)
    assert reg.list()[0].inventory["cpus"] == 128
    assert reg.authenticate(f"{m.id}.{secret2}") == m.id and reg.authenticate(f"{m.id}.{secret}") is None
    # A wrong or unknown previous credential is simply a new machine; a bad token still fails.
    other, _ = reg.join(reg.new_token(), INV, previous=f"{m.id}.wrong")
    assert other.id != m.id and len(reg.list()) == 2
    assert reg.join("nope", INV, previous=f"{m.id}.{secret2}") is None


async def test_running_the_join_line_twice_makes_one_machine(live_hub, tmp_path):
    import asyncio
    hub, conn, reg, url = live_hub
    home = tmp_path / "m"
    home.mkdir()
    env = {"HOME": str(home), "PATH": os.environ["PATH"], "ONECMD_NO_SERVICE": "1"}
    for _ in range(2):
        await hub.on_message(conn, "1", "1", ".join")
        line = conn.sent[-1][1].split("<code>")[1].split("</code>")[0]
        r = await asyncio.to_thread(subprocess.run, ["sh", "-c", line], env=env,
                                    capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
    assert len(reg.list()) == 1


def test_machine_uid_reuses_the_entry_only_when_the_old_one_is_gone(tmp_path):
    clock = Clock()
    reg = Registry(str(tmp_path / "m.sqlite"), clock=clock)
    inv = dict(INV, machine_uid="a" * 32)
    m, _ = reg.join(reg.new_token(), inv)
    assert not m.rejoined
    reg.label(m.name, ["proj"])
    # Still checking in: a second machine with the same uid is a clone of the disk image.
    clone, _ = reg.join(reg.new_token(), inv)
    assert clone.id != m.id and not clone.rejoined and len(reg.list()) == 2
    reg.forget(clone.name)
    # Gone quiet (reinstalled, ~/.1cmd wiped): the same uid comes back to its entry.
    clock.t += 600
    back, secret = reg.join(reg.new_token(), inv)
    assert back.rejoined and (back.id, back.name) == (m.id, m.name)
    assert len(reg.list()) == 1 and reg.list()[0].labels == ("proj",)
    assert reg.authenticate(f"{m.id}.{secret}") == m.id
    # No uid, or a different one: a new machine.
    clock.t += 600
    assert reg.join(reg.new_token(), INV)[0].id != m.id
    assert reg.join(reg.new_token(), dict(INV, machine_uid="b" * 32))[0].id != m.id


async def test_rejoin_is_announced_as_the_same_machine(live_hub, tmp_path):
    import asyncio
    hub, conn, reg, url = live_hub
    home = tmp_path / "m"
    home.mkdir()
    env = {"HOME": str(home), "PATH": os.environ["PATH"], "ONECMD_NO_SERVICE": "1"}
    outs = []
    for _ in range(2):
        await hub.on_message(conn, "1", "1", ".join")
        line = conn.sent[-1][1].split("<code>")[1].split("</code>")[0]
        r = await asyncio.to_thread(subprocess.run, ["sh", "-c", line], env=env,
                                    capture_output=True, text=True, timeout=60)
        outs.append(r.stdout)
    assert "already known" not in outs[0] and "already known to the hub" in outs[1]
    assert _wait(lambda: any("joined again (same machine" in t for _, t in conn.sent))
    assert len(reg.list()) == 1


async def test_dashboard_actions_end_to_end(live_hub, tmp_path):
    """Run a command and a fixed check, rename, switch commands off, add and remove: all from the browser API."""
    import asyncio, json
    hub, conn, reg, url = live_hub
    get = lambda *a, **k: asyncio.to_thread(_http, *a, **k)
    await hub.on_message(conn, "1", "1", ".dash")
    link = conn.sent[-1][1].split("\n")[0]
    sid = (await get(link, method="POST", data=b""))[2]["Set-Cookie"].split(";")[0]
    ok = {"Cookie": sid, "Content-Type": "application/json", "X-1cmd": "1"}

    async def post(path, body, headers=ok):
        status, raw, _ = await get(url + path, method="POST", data=json.dumps(body).encode(), headers=headers)
        return status, json.loads(raw)

    async def finished(job):
        for _ in range(100):
            d = json.loads((await get(url + "/dash/run/" + job, headers={"Cookie": sid}))[1])
            if d["done"]:
                return d["results"]
            await asyncio.sleep(0.2)
        raise AssertionError("run did not finish")

    # Add a machine with a line the dashboard hands out.
    status, d = await post("/dash/join", {"kind": "once"})
    assert status == 200 and d["line"].startswith(f"curl -fsSL {url}/j/") and d["minutes"] == 15
    proc, _ = await asyncio.to_thread(_join_machine, url, d["line"], tmp_path / "m1")
    try:
        name = reg.list()[0].name
        mid = reg.list()[0].id
        assert await asyncio.to_thread(_wait, lambda: hub._broker.listening(mid), 15)
        data = json.loads((await get(url + "/dash/data", headers={"Cookie": sid}))[1])
        assert data["actions"] and ["gpu", "Who is on the GPUs"] in data["checks"]

        # A free-form command: output comes back, and the owner is told in Telegram.
        n = len(conn.sent)
        status, d = await post("/dash/run", {"names": [name, "ghost"], "command": "echo hi-$((6*7)); exit 3"})
        assert status == 200 and d["skipped"] == ["ghost: no such machine"]
        (res,) = await finished(d["job"])
        assert (res["name"], res["exit"]) == (name, 3) and "hi-42" in res["output"]
        assert any("Dashboard ran on " + name in t and "echo hi-" in t for _, t in conn.sent[n:])

        # A fixed check: the browser names it, the hub holds the command; no Telegram note.
        n = len(conn.sent)
        status, d = await post("/dash/run", {"names": [name], "check": "load"})
        (res,) = await finished(d["job"])
        assert res["exit"] == 0 and "load average" in res["output"] and len(conn.sent) == n
        assert (await post("/dash/run", {"names": [name], "check": "rm -rf"}))[0] == 400
        assert (await post("/dash/run", {"names": [name], "command": " "}))[0] == 400
        assert (await post("/dash/run", {"names": [name], "command": "x", "timeout": 9999}))[0] == 400
        assert (await get(url + "/dash/run/nope", headers={"Cookie": sid}))[0] == 404
        assert (await get(url + "/dash/run/" + d["job"]))[0] == 401

        # Rename; commands off means nothing runs; on again.
        status, d = await post("/dash/machine", {"name": name, "action": "rename", "value": "Box-1"})
        assert status == 200 and d["name"] == "box-1" and reg.list()[0].name == "box-1"
        status, d = await post("/dash/machine", {"name": "box-1", "action": "rename", "value": "no spaces"})
        assert status == 400 and d["error"]
        assert (await post("/dash/machine", {"name": "box-1", "action": "exec", "value": False}))[0] == 200
        status, d = await post("/dash/run", {"names": ["box-1"], "command": "echo no"})
        assert d["job"] is None and "commands are off" in d["skipped"][0]
        assert (await post("/dash/machine", {"name": "box-1", "action": "exec", "value": True}))[0] == 200
        assert reg.list()[0].exec_ok

        # The reusable line: shown, replaced, turned off.
        status, d = await post("/dash/join", {"kind": "invite"})
        first = d["line"]
        assert first and (await post("/dash/join", {"kind": "invite"}))[1]["line"] == first
        assert (await post("/dash/join", {"kind": "invite_reset"}))[1]["line"] != first
        assert (await post("/dash/join", {"kind": "invite_off"}))[1]["line"] is None and reg.invite_key() is None

        # Every action needs the signed-in browser and cannot be sent by another site.
        for path, body in (("/dash/run", {"names": ["box-1"], "command": "id"}),
                           ("/dash/machine", {"name": "box-1", "action": "forget"}),
                           ("/dash/join", {"kind": "once"}), ("/dash/decide", {"name": "box-1", "approve": True})):
            assert (await post(path, body, {k: v for k, v in ok.items() if k != "Cookie"}))[0] == 401
            assert (await post(path, body, {k: v for k, v in ok.items() if k != "X-1cmd"}))[0] == 403
            assert (await post(path, body, dict(ok, Origin="https://evil.example")))[0] == 403
        assert len(reg.list()) == 1

        # Remove: gone, and the owner is told.
        assert (await post("/dash/machine", {"name": "box-1", "action": "forget"}))[0] == 200
        assert reg.list() == [] and "box-1 was removed" in conn.sent[-1][1]
        assert (await post("/dash/machine", {"name": "box-1", "action": "forget"}))[0] == 404
    finally:
        proc.kill()


async def test_dashboard_approves_a_waiting_machine(tmp_path):
    from onecmd.hub.web import create_app as mk
    from starlette.testclient import TestClient
    reg = Registry(str(tmp_path / "m.sqlite"), invite_approval=True)
    store = Store(str(tmp_path / "s.sqlite"))
    from onecmd.hub.jobs import Broker
    broker = Broker()
    hub = Hub(store, Supervisor((), "claude", store), "claude", owner_id=1, registry=reg,
              public_url="http://testserver", broker=broker)
    c = TestClient(mk(reg, "http://testserver", broker=broker, hub=hub), follow_redirects=False)
    waiting, _ = reg.join(reg.reset_invite(), INV)
    assert not waiting.approved
    c.post("/dash/login/" + reg.new_dash_token())
    h = {"X-1cmd": "1"}
    d = c.get("/dash/data").json()
    assert d["waiting"][0]["name"] == waiting.name and d["machines"] == []
    assert c.post("/dash/decide", json={"name": waiting.name, "approve": True}, headers=h).json()["message"].endswith("is in.")
    assert [m.name for m in reg.list()] == [waiting.name] and c.get("/dash/data").json()["waiting"] == []
    # Without the bot behind it, the page offers no actions and the hub refuses them.
    bare = TestClient(mk(reg, "http://testserver"), follow_redirects=False)
    bare.post("/dash/login/" + reg.new_dash_token())
    assert bare.get("/dash/data").json()["actions"] is False
    assert bare.post("/dash/join", json={"kind": "once"}, headers=h).status_code == 503


def test_agent_commands_get_a_home_even_from_a_service_without_one(monkeypatch):
    """A root system service has no HOME; ~ in a command must still be the home."""
    import pwd
    import importlib.util
    spec = importlib.util.spec_from_file_location("agent_home_test", AGENT_FILE)
    agent = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(agent)
    monkeypatch.delenv("HOME", raising=False)
    code, out, _ = agent.run_command("echo ~; echo $HOME", 10)
    home = pwd.getpwuid(os.getuid()).pw_dir
    assert code == 0 and out.split() == [home, home]


def test_ssh_diagnosis_names_the_cause():
    from onecmd.hub import fleetkey
    assert "apt install -y openssh-server" in fleetkey.diagnosis("NO_SSHD\n")
    both = fleetkey.diagnosis("ROOT_LOGIN_OFF\nKEY_MISSING\nDONE\n")
    assert "PermitRootLogin" in both and "authorized_keys" in both
    assert "no obvious cause" in fleetkey.diagnosis("DONE\n")
    r = subprocess.run(["/bin/sh", "-c", fleetkey.DIAGNOSE], capture_output=True, text=True, timeout=30,
                       env={"HOME": "/nonexistent-1cmd", "PATH": os.environ["PATH"]})
    assert r.returncode == 0 and "DONE" in r.stdout and "KEY_MISSING" in r.stdout


def test_session_guide_is_kept_current_but_yours_is_left_alone(tmp_path):
    from onecmd.hub import fleetkey
    ours, yours = tmp_path / "a", tmp_path / "b"
    ours.mkdir()
    yours.mkdir()
    (ours / "CLAUDE.md").write_text("# The compute pool\n\nan older guide\n")
    (yours / "CLAUDE.md").write_text("# My project\n")
    fleetkey.write_session_guide(str(ours))
    fleetkey.write_session_guide(str(yours))
    assert (ours / "CLAUDE.md").read_text() == fleetkey.SESSION_GUIDE and "1cmd exec" in fleetkey.SESSION_GUIDE
    assert (yours / "CLAUDE.md").read_text() == "# My project\n"
    assert (yours / "AGENTS.md").read_text() == fleetkey.SESSION_GUIDE


async def test_exec_without_ssh_and_machine_to_machine_relay(live_hub, tmp_path, monkeypatch):
    """1cmd exec goes through the agent; a linked machine reaches a port on another one."""
    import asyncio
    from onecmd.hub import cli
    hub, conn, reg, url = live_hub
    monkeypatch.setattr(cli, "PROXY_PORT", conn.proxy_port)

    async def echo(reader, writer):          # stands in for sshd on machine b
        try:
            while data := await reader.read(4096):
                writer.write(data)
                await writer.drain()
        finally:
            writer.close()
    svc = await asyncio.start_server(echo, "127.0.0.1", 0)
    svc_port = svc.sockets[0].getsockname()[1]
    procs, envs = [], {}
    try:
        for n in ("a", "b"):
            await hub.on_message(conn, "1", "1", ".join")
            line = conn.sent[-1][1].split("<code>")[1].split("</code>")[0]
            p, env = await asyncio.to_thread(_join_machine, url, line, tmp_path / n, hostname=n)
            procs.append(p)
            envs[n] = env
        ma, mb = reg.list()
        assert await asyncio.to_thread(_wait, lambda: all(hub._broker.listening(m.id) for m in (ma, mb)), 15)

        r = await asyncio.to_thread(cli.agent_exec, ma.name, "echo hi from $HOME; exit 3", 20)
        assert r["exit"] == 3 and r["output"].strip() == f"hi from {tmp_path / 'a'}"
        r = await asyncio.to_thread(cli.agent_exec, "nope", "true", 5)
        assert r["exit"] is None and "no machine named" in r["error"]
        # What link sends is longer than a chat line (a Windows machine's host keys alone are 1 kB).
        long = "x=" + "a" * 9000 + "; echo ${#x}"
        r = await asyncio.to_thread(cli.agent_exec, ma.name, long, 20)
        assert r["exit"] == 0 and r["output"].strip() == "9000", r
        r = await asyncio.to_thread(cli.agent_exec, ma.name, "true " + "a" * 16000, 20)
        assert r["exit"] is None and "16000 characters" in r["error"]

        def connect(payload):
            p = subprocess.run([sys.executable, str(tmp_path / "a" / ".1cmd" / "agent.py"), "connect",
                                mb.name, str(svc_port)], input=payload, env=envs["a"],
                               capture_output=True, timeout=60)
            return p.stdout, p.stderr.decode()
        out, err = await asyncio.to_thread(connect, b"")
        assert "not linked" in err and f"1cmd link {ma.name} {mb.name}" in err
        reg.add_peer_link(ma.id, mb.id)
        assert reg.peer_links() == [(ma.name, mb.name)]
        assert not reg.peer_linked(mb.id, ma.id)                 # one direction only
        payload = bytes(range(256)) * 200
        out, err = await asyncio.to_thread(connect, payload)
        assert out == payload, err
    finally:
        for p in procs:
            p.terminate()
            p.wait(10)
        svc.close()


def _load_agent(name="agent_under_test"):
    import importlib.util
    spec = importlib.util.spec_from_file_location(name, AGENT_FILE)
    agent = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(agent)
    return agent


def _drm_card(root, n, slot, vendor, total_mb, used_mb=0, busy=0, temp=None):
    dev = root / "devices" / slot
    dev.mkdir(parents=True)
    for name, value in (("vendor", vendor), ("device", "0x7480"), ("mem_info_vram_total", total_mb * 2 ** 20),
                        ("mem_info_vram_used", used_mb * 2 ** 20), ("gpu_busy_percent", busy)):
        (dev / name).write_text(f"{value}\n")
    if temp is not None:
        (dev / "hwmon" / "hwmon3").mkdir(parents=True)
        (dev / "hwmon" / "hwmon3" / "temp1_input").write_text(f"{temp * 1000}\n")
    (root / f"card{n}").mkdir()
    (root / f"card{n}" / "device").symlink_to(dev)
    (root / f"card{n}-HDMI-A-1").mkdir()                 # a connector, not a card


def test_agent_reads_amd_cards_from_the_linux_driver(tmp_path, monkeypatch):
    """AMD cards have no nvidia-smi: the agent reads the amdgpu driver's own files."""
    agent = _load_agent("agent_amd_linux")
    _drm_card(tmp_path, 0, "0000:00:02.0", "0x8086", 0)                    # Intel graphics: not listed
    _drm_card(tmp_path, 10, "0000:0a:00.0", "0x1002", 24560, used_mb=20000, busy=97, temp=71)
    _drm_card(tmp_path, 2, "0000:03:00.0", "0x1002", 16368, used_mb=812, busy=3)
    _drm_card(tmp_path, 1, "0000:05:00.0", "0x1002", 512)                  # the graphics inside a Ryzen: not listed
    (tmp_path / "version").write_text("drm 1.1.0\n")
    agent._pci_names.update({"0000:0a:00.0": "AMD Radeon RX 7900 XTX"})
    monkeypatch.setattr(agent.shutil, "which", lambda name: None)           # no lspci, no nvidia-smi
    cards = agent._amd_linux(str(tmp_path))
    assert cards == [
        {"name": "AMD Radeon 7480", "vram_mb": 16368, "util": 3, "mem_used_mb": 812, "temp_c": None},
        {"name": "AMD Radeon RX 7900 XTX", "vram_mb": 24560, "util": 97, "mem_used_mb": 20000, "temp_c": 71}]
    # lspci's line gives the name people know.
    monkeypatch.setattr(agent.shutil, "which", lambda name: "/usr/bin/lspci" if name == "lspci" else None)
    monkeypatch.setattr(agent, "_run", lambda cmd, timeout=10: '03:00.0 "VGA compatible controller" "Advanced Micro '
                        'Devices, Inc. [AMD/ATI]" "Navi 33 [Radeon RX 7600/7600 XT/7600M XT]" -rc0 "Sapphire" "Device 1"\n')
    agent._pci_names.clear()
    assert agent._pci_name("0000:03:00.0", "0x7480") == "AMD Radeon RX 7600"
    # In the inventory and the usage report they follow NVIDIA's cards, with the same order in both.
    monkeypatch.setattr(agent, "_amd", lambda usage=False: cards)
    monkeypatch.setattr(agent, "_nvidia_gpus", lambda: [{"name": "NVIDIA L4", "vram_mb": 23034}])
    monkeypatch.setattr(agent, "_nvidia_metrics", lambda: [{"index": 0, "util": 0, "mem_used_mb": 1, "mem_total_mb": 23034, "temp_c": 30}])
    assert [g.get("vendor") for g in agent._gpus()] == [None, "amd", "amd"]
    assert [(g["index"], g["mem_total_mb"], g["util"]) for g in agent._gpu_metrics()] == [(0, 23034, 0), (1, 16368, 3), (2, 24560, 97)]
    # A driver file that reads oddly never stops the check-in.
    monkeypatch.undo()
    monkeypatch.setattr(agent, "_amd_linux", lambda: 1 / 0)
    monkeypatch.setattr(agent.sys, "platform", "linux")
    assert agent._amd() == []


def test_agent_finds_nvidia_smi_under_wsl(tmp_path, monkeypatch):
    """A service in WSL has no /usr/lib/wsl/lib on its PATH, and that is where nvidia-smi is."""
    agent = _load_agent("agent_wsl")
    lib = tmp_path / "wsl"
    lib.mkdir()
    monkeypatch.setenv("PATH", "/usr/bin:/bin")
    agent._wsl_path(str(lib))                                # not WSL, or no NVIDIA driver on its Windows
    assert os.environ["PATH"] == "/usr/bin:/bin"
    smi = lib / "nvidia-smi"
    smi.write_text("#!/bin/sh\necho 'NVIDIA TITAN V, 12288'\necho 'NVIDIA GeForce RTX 2080, 8192'\n")
    smi.chmod(0o755)
    agent._wsl_path(str(lib))
    agent._wsl_path(str(lib))
    assert os.environ["PATH"] == f"/usr/bin:/bin:{lib}"       # last, and once
    assert agent._nvidia_gpus() == [{"name": "NVIDIA TITAN V", "vram_mb": 12288},
                                    {"name": "NVIDIA GeForce RTX 2080", "vram_mb": 8192}]
    assert str(lib) in agent._login_env()["PATH"]


def test_agent_reads_amd_cards_from_windows_counters():
    """On Windows: DirectX's registry entries name the cards, the performance counters say which are there and how busy."""
    agent = _load_agent("agent_amd_windows")
    adapters = [(0, 0x10de, "NVIDIA GeForce RTX 2080", 7989),               # taken out of the machine: no luid
                (0x8950, 0x1002, "AMD Radeon RX 7600 XT", 16344),
                (0x9000, 0x1002, "AMD Radeon(TM) Graphics", 512),            # inside the CPU
                (0x1_0000_0001, 0x1002, "AMD Radeon RX 7900 XTX", 24560),
                (0x7777, 0x1002, "AMD Radeon RX 6800", 16000),               # known to DirectX, absent from the counters
                (0xae34, 0x1414, "Microsoft Basic Render Driver", 0)]
    samples = {r"\GPU Adapter Memory(*)\Dedicated Usage": {
                   "luid_0x00000000_0x00008950_phys_0": 5588 * 2 ** 20, "luid_0x00000001_0x00000001_phys_0": 0.0,
                   "luid_0x00000000_0x0000ae34_phys_0": 0.0},
               r"\GPU Engine(*)\Utilization Percentage": {
                   "pid_4_luid_0x00000000_0x00008950_phys_0_eng_2_engtype_Compute 0": 11.0,
                   "pid_9_luid_0x00000000_0x00008950_phys_0_eng_2_engtype_Compute 0": 7.2,
                   "pid_9_luid_0x00000000_0x00008950_phys_0_eng_0_engtype_3D": 4.0,
                   "pid_9_luid_0x00000001_0x00000001_phys_0_eng_0_engtype_3D": 250.0}}
    asked = []
    counters = lambda path: asked.append(path) or samples[path]
    assert agent._amd_windows(True, adapters, counters) == [
        {"name": "AMD Radeon RX 7600 XT", "vram_mb": 16344, "util": 18, "mem_used_mb": 5588, "temp_c": None},
        {"name": "AMD Radeon RX 7900 XTX", "vram_mb": 24560, "util": 100, "mem_used_mb": 0, "temp_c": None}]
    # The inventory does not read the load: that counter is a rate since the last reading, which is the usage report's.
    asked.clear()
    assert [c["util"] for c in agent._amd_windows(False, adapters, counters)] == [None, None]
    assert asked == [r"\GPU Adapter Memory(*)\Dedicated Usage"]
    # Counters that cannot be opened: the cards DirectX has a luid for are still listed, without usage.
    cards = agent._amd_windows(True, adapters, lambda path: None)
    assert [(c["name"], c["mem_used_mb"], c["util"]) for c in cards][0] == ("AMD Radeon RX 7600 XT", None, None) and len(cards) == 3


def test_link_sets_up_keys_on_both_ends(tmp_path):
    """1cmd link, with each machine's commands run locally in its own home and a stand-in ssh."""
    import shutil
    from onecmd.hub import peerlink
    reg = Registry(str(tmp_path / "m.sqlite"))
    homes = {"a": tmp_path / "a", "b": tmp_path / "b"}
    for h in homes.values():
        h.mkdir()
    fake = tmp_path / "bin"
    fake.mkdir()
    (fake / "ssh").write_text('#!/bin/sh\necho "$@" >> "$HOME/ssh.log"\n[ -f "$HOME/ssh-ok" ] || { echo "no route to b" >&2; exit 255; }\n')
    (fake / "ssh-keyscan").write_text("#!/bin/sh\nexit 1\n")
    for f in fake.iterdir():
        f.chmod(0o755)

    def run(name, cmd, timeout):
        p = subprocess.run(["/bin/sh", "-c", cmd], capture_output=True, text=True, timeout=timeout,
                           env={"HOME": str(homes[name]), "PATH": f"{fake}:{os.environ['PATH']}"})
        return {"exit": p.returncode, "output": p.stdout + p.stderr}
    src = {"name": "a", "id": "ida", "user": "u", "login": "u", "root": "", "origin": "198.51.100.7"}
    dst = {"name": "b", "id": "idb", "user": "u", "login": "u", "root": "", "origin": "8.8.4.4"}
    # No current agent in a's home yet: it says why, after doing its part.
    ok, msg = peerlink.link(src, dst, reg, run)
    assert not ok and "older than 0.10" in msg
    pub = (homes["a"] / ".ssh" / "id_1cmd_peer.pub").read_text().strip()
    assert pub.startswith("ssh-ed25519 ") and pub.endswith("1cmd-peer-a")
    ak = homes["b"] / ".ssh" / "authorized_keys"
    assert ak.read_text().splitlines() == [pub]
    assert reg._links() == {("ida", "idb")}

    (homes["a"] / ".1cmd").mkdir()
    shutil.copy(AGENT_FILE, homes["a"] / ".1cmd" / "agent.py")
    (homes["a"] / ".ssh" / "config").write_text("Host *\n    ServerAliveInterval 30\n")
    ok, msg = peerlink.link(src, dst, reg, run)                    # ssh still fails: said, with ssh's words
    assert not ok and "no route to b" in msg and ak.read_text().splitlines() == [pub]   # idempotent
    (homes["a"] / "ssh-ok").write_text("")
    ok, msg = peerlink.link(src, dst, reg, run)
    assert ok and "`ssh b` logs in to b as u" in msg and "through the hub" in msg
    cfg = (homes["a"] / ".ssh" / "config").read_text()
    assert cfg.count("# 1cmd link: b (begin)") == 1 and cfg.index("Host b m-b") < cfg.index("Host *")
    proxy = next(l for l in cfg.splitlines() if "ProxyCommand" in l)
    # Every connection finds its own way: b's addresses to try first (the public one the hub
    # sees it at included), the hub otherwise.
    assert " connect b 22" in proxy and "--try" in proxy and proxy.rstrip().endswith("8.8.4.4")
    pinned = [l for l in (homes["a"] / ".ssh" / "known_hosts_1cmd").read_text().splitlines() if l]
    if pinned:                                  # this host has ssh host keys to read: they are pinned
        assert all(l.startswith("1cmd-b ssh-") or l.startswith("1cmd-b ecdsa-") for l in pinned)
        assert "StrictHostKeyChecking yes" in cfg
    assert (homes["a"] / "ssh.log").read_text().splitlines()[-1].endswith("b true")

    ok, msg = peerlink.unlink(src, dst, reg, run)
    assert ok and ak.read_text().strip() == "" and reg._links() == set()
    assert (homes["a"] / ".ssh" / "config").read_text() == "Host *\n    ServerAliveInterval 30\n"


def test_link_checks_who_and_what_before_touching_anything(tmp_path):
    from onecmd.hub import peerlink
    reg = Registry(str(tmp_path / "m.sqlite"))
    reg.join(reg.new_token(), dict(hostname="a", user="erik"))
    reg.join(reg.new_token(), dict(hostname="b", user="erik", machine_uid="uid-b"))
    reg.join(reg.new_token(), dict(hostname="c", user="erik", root="sudo", machine_uid="uid-c"))
    ran = []
    run = lambda name, cmd, t: ran.append((name, cmd)) or {"exit": 1, "output": "", "error": "stop here"}
    assert peerlink.do(reg, "link", "a", "nope", run) == (False, "no machine named 'nope'")
    assert peerlink.do(reg, "link", "a", "m-a", run)[1] == "from and to are the same machine"
    ok, msg = peerlink.do(reg, "link", "a", "dev@b", run)          # another account needs root there
    assert not ok and "agent.py root on" in msg and ran == []
    ok, msg = peerlink.do(reg, "link", "a", "dev@c", run)          # c has sudo: it goes ahead
    assert not ok and "stop here" in msg and ran and ran[0][0] == "a"
    from onecmd.hub import pool
    table = pool.table(pool.snapshot(reg))
    assert "USER" in table.splitlines()[0] and "erik+sudo" in table


def test_a_connection_goes_direct_only_to_the_machine_itself(tmp_path, monkeypatch):
    """`agent.py connect --try`: an address counts only when it answers with the pinned host key."""
    agent = _load_agent("agent_route_test")
    (tmp_path / ".ssh").mkdir()
    (tmp_path / ".ssh" / "known_hosts_1cmd").write_text("1cmd-b ssh-ed25519 AAAAright\n1cmd-other ssh-ed25519 AAAAother\n")
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setattr(agent, "ROUTES", str(tmp_path / "routes.json"))
    monkeypatch.setattr(agent.shutil, "which", lambda name: "/usr/bin/" + name)
    srv = socket.socket()
    srv.bind(("127.0.0.1", 0))
    srv.listen(8)
    port = srv.getsockname()[1]
    answers = {"127.0.0.1": "127.0.0.1 ssh-ed25519 AAAAother\n"}
    scans = []
    monkeypatch.setattr(agent, "_run", lambda cmd, timeout=10: scans.append(cmd[-1]) or answers.get(cmd[-1], ""))
    try:
        # Something else lives at that address here (another network): not used, and remembered briefly.
        assert agent._direct_route("b", port, ["127.0.0.1"]) is None
        assert agent._direct_route("b", port, ["127.0.0.1"]) is None and len(scans) == 1
        os.remove(tmp_path / "routes.json")
        answers["127.0.0.1"] = "# comment\n127.0.0.1 ssh-rsa AAAAzzz\n127.0.0.1 ssh-ed25519 AAAAright\n"
        assert agent._direct_route("b", port, ["192.0.2.1", "127.0.0.1"]) == "127.0.0.1"
        assert agent._direct_route("b", port, ["127.0.0.1"]) == "127.0.0.1" and len(scans) == 2   # remembered
        assert agent._direct_route("never-linked", port, ["127.0.0.1"]) is None                   # no pinned key
        assert agent._direct_route("b", port, []) is None
    finally:
        srv.close()


def test_agent_reports_root_without_pestering_sudo(tmp_path, monkeypatch):
    agent = _load_agent("agent_root_test")
    monkeypatch.setattr(agent, "ROOT_MARK", str(tmp_path / "root-check"))
    asked = []

    class R:
        returncode = 1
    monkeypatch.setattr(agent.subprocess, "run", lambda *a, **k: asked.append(a[0]) or R())
    monkeypatch.setattr(agent.os, "getuid", lambda: 1000)
    assert agent._root_state() == "" and agent._root_state() == "" and asked == [["sudo", "-n", "true"]]
    R.returncode = 0
    (tmp_path / "root-check").write_text("x")          # `agent.py root on` leaves this: look again now
    assert agent._root_state() == "sudo" and len(asked) == 2
    monkeypatch.setattr(agent.os, "getuid", lambda: 0)
    assert agent._root_state() == "root" and len(asked) == 2


def test_join_offers_root_once_and_can_be_told_not_to():
    from onecmd.hub.web import JOIN_SCRIPT
    tail = JOIN_SCRIPT[JOIN_SCRIPT.index("ONECMD_NO_SERVICE"):]
    assert 'agent.py" root on </dev/tty || true' in tail and "ONECMD_NO_ROOT" in tail and "sudo -n true" in tail
    # Root first, so that a user without a systemd session of their own still gets a real service.
    assert tail.index("root on") < tail.index('agent.py" service') < tail.index("This machine now reports")
    r = subprocess.run(["/bin/sh", "-n"], input=JOIN_SCRIPT, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_guide_update_is_reported_once(tmp_path):
    from onecmd.hub import fleetkey
    folder = tmp_path / "ops"
    folder.mkdir()
    assert fleetkey.write_session_guide(str(folder)) is False            # a new file is not an update
    (folder / "CLAUDE.md").write_text(fleetkey.SESSION_GUIDE + "old\n")
    assert fleetkey.write_session_guide(str(folder)) is True
    assert fleetkey.write_session_guide(str(folder)) is False


def test_agent_service_never_takes_its_jobs_down_with_it(tmp_path, monkeypatch):
    """One job out of memory, or an agent restart, must not end the other jobs or a tmux."""
    unit = _load_agent("agent_unit_text")._unit_text(user="dev", wanted="multi-user.target")
    assert "KillMode=process\nOOMPolicy=continue\n" in unit and "\nUser=dev\n" in unit
    assert unit.index("[Service]") < unit.index("ExecStart=") < unit.index("[Install]\nWantedBy=multi-user.target")
    hub_unit = open(os.path.join(os.path.dirname(AGENT_FILE), "..", "..", "install-hub.sh")).read()
    assert "KillMode=process\nOOMPolicy=continue\n" in hub_unit
    agent = _load_agent("agent_unit_test")
    unit = tmp_path / "onecmd-agent.service"
    old = "[Unit]\nDescription=1cmd machine agent\n\n[Service]\nEnvironment=HOME=/root\nKillMode=control-group\nRestart=on-failure\n\n[Install]\nWantedBy=default.target\n"
    unit.write_text(old)
    assert agent._protect_unit(str(unit), reload=False) is True
    text = unit.read_text()
    assert "[Service]\nKillMode=process\nOOMPolicy=continue\nEnvironment=HOME=/root\nRestart=on-failure\n" in text
    assert "control-group" not in text and text.endswith("WantedBy=default.target\n")
    assert agent._protect_unit(str(unit), reload=False) is False and unit.read_text() == text
    assert agent._protect_unit(str(tmp_path / "none.service"), reload=False) is False

    # Jobs start in a scope of their own where systemd-run works, plainly where it does not.
    tried = []

    class R:
        def __init__(self, code):
            self.returncode = code
    monkeypatch.setattr(agent.shutil, "which", lambda n: "/usr/bin/" + n)
    monkeypatch.setattr(agent.os, "getuid", lambda: 1000)
    monkeypatch.setattr(agent.subprocess, "run", lambda a, **k: tried.append(a) or R(0 if "-p" not in a else 1))
    assert agent._scope_prefix() == ["systemd-run", "--scope", "--quiet", "--user", "--collect"]
    assert len(tried) == 2 and agent._scope_prefix() and len(tried) == 2          # asked once
    agent._scope = None
    monkeypatch.setattr(agent.subprocess, "run", lambda a, **k: R(1))
    assert agent._scope_prefix() == []
    agent._scope = None
    monkeypatch.undo()
    code, out, _ = agent.run_command("echo works", 20)                            # whatever this host has
    assert code == 0 and out.strip() == "works"


def test_agent_names_what_can_go_wrong_where_it_runs(tmp_path, monkeypatch):
    agent = _load_agent("agent_risk_test")
    monkeypatch.delenv("INVOCATION_ID", raising=False)
    monkeypatch.delenv("XPC_SERVICE_NAME", raising=False)
    asked = []

    def show(cmd, timeout=10):
        if cmd[0] == "loginctl":
            return "Linger=no\n"
        asked.append(cmd)
        return "ManagedOOMMemoryPressure=kill\nManagedOOMSwap=auto\n" if "user.slice" in cmd else "ManagedOOMMemoryPressure=auto\n"
    monkeypatch.setattr(agent, "_run", show)
    cg = tmp_path / "cgroup"
    cg.write_text("0::/user.slice/user-1000.slice/user@1000.service/app.slice/onecmd-agent.service\n")
    real_open = open
    monkeypatch.setattr("builtins.open", lambda p, *a, **k: real_open(str(cg) if p == "/proc/self/cgroup" else p, *a, **k))
    assert agent._risks() == ["no-service", "no-linger", "oomd:user.slice"]
    # Every level above the agent is looked at, the system's with systemctl, the user's own with --user.
    units = [(c[-5], "--user" in c) for c in asked]
    assert units == [("user.slice", False), ("user-1000.slice", False), ("user@1000.service", False),
                     ("app.slice", True), ("onecmd-agent.service", True)]
    assert agent._risks() and len(asked) == 5                         # not asked again within the hour
    agent._risks_seen = None
    monkeypatch.setenv("INVOCATION_ID", "abc")
    cg.write_text("0::/system.slice/onecmd-agent.service\n")
    assert agent._risks() == []


def test_owner_hears_of_a_risk_once(tmp_path):
    from onecmd.hub.web import risk_text
    assert "agent.py service" in risk_text("no-service") and "enable-linger" in risk_text("no-linger")
    assert "user.slice" in risk_text("oomd:user.slice") and "ManagedOOMMemoryPressure=auto" in risk_text("oomd:user.slice")
    hub, store = _hub(tmp_path, owner_id=1)
    reg = Registry(str(tmp_path / "m.sqlite"))
    hub._registry = reg
    m, _ = reg.join(reg.new_token(), dict(hostname="box", user="erik", risks=["no-service"]))
    first = hub.machine_risk_notices()
    assert len(first) == 1 and first[0].startswith("box: the agent is a plain background process")
    assert hub.machine_risk_notices() == []
    reg.heartbeat(m.id, dict(hostname="box", user="erik", risks=["no-service", "oomd:user.slice"]))
    assert [n.split(":")[1].split()[0] for n in hub.machine_risk_notices()] == ["systemd-oomd"]
    reg.heartbeat(m.id, dict(hostname="box", user="erik", risks=[]))
    assert hub.machine_risk_notices() == [] and store.get(f"risks_told.{m.id}") == ""
    from onecmd.hub import pool
    assert pool.snapshot(reg)[0]["risks"] == []


def test_hub_pins_the_host_keys_the_machine_reports(tmp_path):
    """A machine reinstalled and joined again has new host keys; the hub must not refuse it."""
    from onecmd.hub import fleetkey
    assert "HOSTKEY" in fleetkey.install_command("ssh-ed25519 AAAA x") and fleetkey.install_command("k").endswith("exit $rc")
    kh = tmp_path / ".ssh" / "known_hosts_1cmd"
    assert fleetkey.pin_host_keys("box", "ok /root/.ssh/authorized_keys\n", home=tmp_path) == 0 and not kh.exists()
    out = "ok f\nHOSTKEY ssh-ed25519 AAAAold\nHOSTKEY ssh-rsa AAAArsa\nHOSTKEY broken\n"
    assert fleetkey.pin_host_keys("box", out, home=tmp_path) == 2
    with open(kh, "a") as f:
        f.write("m-other ssh-ed25519 AAAAother\n")
    assert fleetkey.pin_host_keys("box", "HOSTKEY ssh-ed25519 AAAAnew\n", home=tmp_path) == 1
    lines = kh.read_text().splitlines()
    assert sorted(lines) == ["m-box ssh-ed25519 AAAAnew", "m-other ssh-ed25519 AAAAother"]
    assert not (tmp_path / ".ssh" / "known_hosts_1cmd.old").exists()
    fleetkey.unpin_host_keys("box", home=tmp_path)
    assert kh.read_text().splitlines() == ["m-other ssh-ed25519 AAAAother"]


# ---- Windows machines ------------------------------------------------------------------
# What can be checked without Windows; tests/test_windows.py does the rest on Windows.

async def test_join_link_answers_powershell_with_powershell(live_hub):
    import asyncio
    import urllib.request
    hub, conn, reg, url = live_hub
    from onecmd.hub.web import windows_line
    line = hub.join_line()
    assert windows_line(line) == f"irm {line.split()[2]} | iex" and windows_line(None) is None

    def get(link, agent):
        req = urllib.request.Request(link, headers={"User-Agent": agent})
        return urllib.request.urlopen(req, timeout=10).read().decode()
    link = line.split()[2]
    ps = await asyncio.to_thread(get, link, "Mozilla/5.0 (Windows NT 10.0; Microsoft Windows 10.0.26100; en-US) "
                                 "PowerShell/7.5.4")
    sh = await asyncio.to_thread(get, link, "curl/8.5.0")
    assert sh.startswith("#!/bin/sh") and "python3" in sh
    assert not ps.startswith("#!") and f"$Hub = '{url}'" in ps and "$Token = '" + link.rsplit("/", 1)[1] + "'" in ps
    assert "__" not in ps and "python-3.12.10-embed-$Arch.zip" in ps and "SHA256" in ps
    assert ps.index("$Agent join") < ps.index("$Agent service")
    bad = await asyncio.to_thread(get, url + "/j/" + "x" * 24, "WindowsPowerShell/5.1")
    assert bad.startswith("Write-Host") and "expired" in bad
    await hub.on_message(conn, "1", "1", ".join")
    assert "On Windows, in PowerShell" in conn.sent[-1][1] and "| iex</code>" in conn.sent[-1][1]


def test_windows_gets_powershell_from_the_hub():
    import base64
    from onecmd.hub import fleetkey
    from onecmd.hub.cli import remote_command
    pub = "ssh-ed25519 AAAAtest 1cmd-hub-to-fleet"
    for shell in ("powershell", "pwsh"):
        script = fleetkey.install_command(pub, shell)
        assert "administrators_authorized_keys" in script and f"-Value '{pub}'" in script and "__" not in script
        assert "ListenAddress 127.0.0.1" in script and "umask" not in script
        assert "Get-Service sshd" in fleetkey.diagnose_command(shell)
    assert fleetkey.install_command(pub).startswith("umask 077") and fleetkey.diagnose_command() == fleetkey.DIAGNOSE
    assert "administrator rights" in fleetkey.diagnosis("WIN_SSHD_NEEDS_ADMIN\nDONE")
    assert "Win32-OpenSSH" in fleetkey.diagnosis("WIN_SSHD_INSTALL_FAILED checksum")

    assert remote_command("python train.py", [0, 1]) == "export CUDA_VISIBLE_DEVICES=0,1; python train.py"
    assert remote_command("python train.py", [0], "pwsh") == "$env:CUDA_VISIBLE_DEVICES = '0'; python train.py"
    over_ssh = remote_command("python train.py", [0], "powershell", ssh=True)
    assert over_ssh.startswith("powershell -NoProfile -NonInteractive -EncodedCommand ")
    text = base64.b64decode(over_ssh.split()[-1]).decode("utf-16-le")
    assert "$env:CUDA_VISIBLE_DEVICES = '0'; python train.py" in text and "exit $LASTEXITCODE" in text


def test_pool_shows_a_windows_machine_and_link_refuses_it(tmp_path):
    from onecmd.hub import peerlink, pool
    from onecmd.hub.web import risk_text
    reg = Registry(str(tmp_path / "m.sqlite"))
    win = {"hostname": "desk", "os": "Windows 11 Professional", "cpus": 16, "mem_mb": 65536, "user": "erik",
           "shell": "powershell", "root": "admin", "risks": ["sleeps"]}
    a = reg.join(reg.new_token(), win)[0]
    b = reg.join(reg.new_token(), {"hostname": "box", "os": "Ubuntu 24.04", "cpus": 8, "mem_mb": 8192, "user": "u"})[0]
    for m in (a, b):
        reg.heartbeat(m.id, None)
    snap = {m["name"]: m for m in pool.snapshot(reg)}
    assert snap[a.name]["shell"] == "powershell" and snap[a.name]["root"] == "admin"
    assert snap[b.name]["shell"] == "sh"
    assert "erik+admin" in pool.table(list(snap.values()))
    ok, msg = peerlink.do(reg, "link", b.name, "other@" + a.name, lambda *x: {"exit": 1})
    assert not ok and "Windows machine" in msg
    # Linking to and from Windows: each side is spoken to in its own shell.
    sent = []

    def run(name, cmd, timeout):
        sent.append((name, cmd))
        if "ssh-keygen" in cmd or "base64" in cmd and len(sent) == 1:
            return {"exit": 0, "output": "ssh-ed25519 AAAApeer 1cmd-peer-x\n"}
        if "ADDRS" in cmd:
            return {"exit": 0, "output": "ADDRS 192.168.1.9\nHOSTKEY ssh-ed25519 AAAAhost\n"}
        return {"exit": 0, "output": json.dumps({"ok": True, "how": "relay", "host": ""}) + "\n"}
    ok, msg = peerlink.do(reg, "link", a.name, b.name, run)
    assert ok and "Windows has no rsync" in msg, msg
    assert sent[0][0] == a.name and sent[0][1].startswith("& (Join-Path $env:USERPROFILE '.1cmd\\python\\python.exe') -c ")
    assert sent[1][0] == b.name and "hostname -I" in sent[1][1]
    assert sent[2][0] == a.name and sent[2][1].startswith("& (Join-Path")
    del sent[:]
    ok, msg = peerlink.do(reg, "link", b.name, a.name, run)
    assert ok, msg
    assert "ssh-keygen" in sent[0][1] and sent[1][0] == a.name and "administrators_authorized_keys" in sent[1][1]
    assert "AAAApeer" in sent[1][1] and sent[2][1].startswith("python3 -c ")
    for code in ("no-task", "login-only"):
        assert "agent.py service" in risk_text(code) and "python3" not in risk_text(code)
    assert "powercfg" in risk_text("sleeps")


def test_link_scripts_run_with_any_python(tmp_path):
    """What link sends a Windows machine is one python line with no quoting left to PowerShell."""
    import base64
    import re
    from onecmd.hub import peerlink
    cmd = peerlink._py("import sys\nprint('got', sys.argv[1:])", 'a "quoted" $arg', "second", win=True)
    loader = re.search(r'-c "(.*?)"', cmd).group(1)
    args = cmd.rsplit('"', 1)[1].split()
    r = subprocess.run([sys.executable, "-c", loader] + args, capture_output=True, text=True)
    assert r.stdout.strip() == "got ['a \"quoted\" $arg', 'second']", r.stderr
    assert '"' not in loader and "$" not in loader and "`" not in loader
    for script in (peerlink.CONFIGURE, peerlink.UNCONFIGURE, peerlink.WIN_KEY):
        compile(script, "s", "exec")
    # With the three host keys of a Windows machine it still fits what the hub host may send.
    from onecmd.hub import jobs
    args = json.dumps({"dst": "m" * 40, "user": "u" * 30, "addrs": ["192.168.100.100"] * 5,
                       "hostkeys": ["ssh-rsa " + "A" * 560, "ecdsa-sha2-nistp256 " + "A" * 140, "ssh-ed25519 " + "A" * 68]})
    for win in (False, True):
        assert len(peerlink._py(peerlink.CONFIGURE, args, win=win)) < jobs.MAX_LOCAL * 0.6


def test_agent_windows_pieces_load_everywhere():
    """The Windows half of the agent is plain Python until it is called: it must at least be sound."""
    import xml.etree.ElementTree as ET
    agent = _load_agent("agent_windows_pieces")
    assert agent.WIN is False and agent._NOWIN == {}
    xml = agent._win_task_xml("S-1-5-21-1-2-3-1001", True, r"C:\Users\a & b\pythonw.exe", '"C:\\x\\agent.py" supervise boot')
    root = ET.fromstring(xml.split("?>", 1)[1])
    ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
    assert root.find(".//t:Command", ns).text == r"C:\Users\a & b\pythonw.exe"
    assert root.find(".//t:UserId", ns).text == "S-1-5-21-1-2-3-1001"
    assert agent.inventory()["shell"] == "sh"
    assert agent.PS_TAIL.strip().endswith("exit 0")


async def test_a_job_is_not_handed_to_a_poll_whose_agent_is_gone(live_hub):
    import asyncio
    import urllib.request
    hub, conn, reg, url = live_hub
    m, secret = reg.join(reg.new_token(), {"hostname": "box", "cpus": 2, "mem_mb": 2048})
    auth = f"{m.id}.{secret}"
    host, port = url.split("//")[1].split(":")
    dead = socket.create_connection((host, int(port)))
    dead.sendall((f"POST /api/poll HTTP/1.1\r\nHost: {host}\r\nAuthorization: Bearer {auth}\r\n"
                  "Content-Type: application/json\r\nContent-Length: 2\r\n\r\n{}").encode())
    await asyncio.sleep(0.5)
    dead.close()                                   # the agent died with its poll open
    await asyncio.sleep(0.5)
    fut = hub._broker.submit(m.id, "echo hi", 30)

    def poll():
        req = urllib.request.Request(url + "/api/poll", data=b"{}", method="POST",
                                     headers={"Authorization": "Bearer " + auth, "Content-Type": "application/json"})
        return json.loads(urllib.request.urlopen(req, timeout=20).read())
    await asyncio.sleep(2.5)                       # longer than the dead poll would have been held
    got = await asyncio.to_thread(poll)
    assert got["job"] and got["job"]["cmd"] == "echo hi" and not fut.done()
