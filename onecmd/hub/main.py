"""Entry point: `1cmd-hub run` | `1cmd-hub check`."""
from __future__ import annotations

import argparse
import asyncio
import logging
import os
import shutil
import sys

from onecmd.hub import claude_cli
from onecmd.hub.config import ConfigError, HubConfig, config_path, load
from onecmd.store import Store

log = logging.getLogger("onecmd.hub")


def check(cfg: HubConfig | None, cfg_error: str = "") -> int:
    """Print what would stop the hub from working.  Returns a process exit code."""
    problems = 0

    def line(ok: bool, text: str) -> None:
        nonlocal problems
        problems += 0 if ok else 1
        print(("ok    " if ok else "FAIL  ") + text)

    line(cfg is not None, f"config {config_path()}" + (f": {cfg_error}" if cfg_error else ""))
    line(shutil.which("tmux") is not None, "tmux installed")
    claude = claude_cli.find_claude(cfg.claude_bin if cfg else None)
    line(claude is not None, f"claude CLI: {claude or 'not found'}")
    if claude:
        st = claude_cli.auth_status(claude)
        from onecmd.hub.bot import format_auth
        line(st.remote_control_capable, format_auth(st))
    shadow = [k for k in claude_cli.SHADOWING_ENV if os.environ.get(k)]
    print(("note  " + ", ".join(shadow) + " is set here; the hub removes it for Claude")
          if shadow else "ok    no API key / token overriding the claude.ai login")
    if cfg:
        line(bool(cfg.token), "Telegram token set")
        print(("ok    machines can join via " + cfg.public_url) if cfg.public_url else
              "note  public_url not set: .join (adding other machines) is off")
        print(f"ok    {len(cfg.sessions)} session(s) in hub.toml"
              + (": " + ", ".join(s.name for s in cfg.sessions) if cfg.sessions else "")
              + " (add more from Telegram with .add)")
    return 1 if problems else 0


async def _run(cfg: HubConfig, claude: str) -> None:
    from onecmd.connectors.telegram import TelegramConnector
    from onecmd.hub.bot import Hub
    from onecmd.hub.rc import Supervisor

    cfg.state_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(cfg.state_dir, 0o700)
    store = Store(str(cfg.state_dir / "hub.sqlite"))
    from onecmd.hub.config import stored_sessions
    taken = {s.name for s in cfg.sessions}
    extra = tuple(s for s in stored_sessions(store) if s.name not in taken)
    sup = Supervisor(cfg.sessions + extra, claude, store)
    from onecmd.hub.fleetkey import write_session_guide
    for spec in cfg.sessions + extra:             # keep the pool guide in session folders current
        # A running session read the old guide when it started; say that it changed.
        if write_session_guide(str(spec.dir)) and sup.tell(
                spec.name, "[1cmd hub] The pool guide in this folder (CLAUDE.md) changed with a hub update. "
                "Read it again before your next step that involves a machine; no reply needed."):
            log.info("told session %s that the pool guide changed", spec.name)
    from onecmd.hub.machines import Registry
    registry = Registry(str(cfg.state_dir / "machines.sqlite"), invite_approval=cfg.invite_approval)
    from onecmd.hub.jobs import Broker
    from onecmd.hub.tunnel import Tunnels
    broker = Broker() if cfg.public_url else None
    tunnels = Tunnels(broker) if broker else None
    fleet_pubkey = None
    if broker is not None:
        from onecmd.hub import fleetkey
        fleet_pubkey = fleetkey.ensure_key()
        fleetkey.ensure_ssh_config()
        if claude:
            fleetkey.ensure_mcp(claude)
    hub = Hub(store, sup, claude, owner_id=cfg.owner_id, pair_code=cfg.pair_code,
              registry=registry, public_url=cfg.public_url, broker=broker,
              fleet_pubkey=fleet_pubkey, verify_ssh=broker is not None)
    # Keep messages sent during a hub restart: an approval must not vanish.
    tg = TelegramConnector(token=cfg.token, drop_pending=False)
    hub.bind(tg)

    tasks = {asyncio.create_task(tg.start(hub.on_message, hub.on_callback)),
             asyncio.create_task(hub.monitor(tg))}
    if cfg.public_url:
        import uvicorn
        from onecmd.hub.web import create_app
        host, _, port = cfg.listen.rpartition(":")
        phost, _, pport = (os.environ.get("ONECMD_PROXY_LISTEN", "127.0.0.1:8788")).rpartition(":")
        app = create_app(registry, cfg.public_url, on_joined=hub.on_machine_joined,
                         broker=broker, tunnels=tunnels, hub=hub,
                         proxy_host=phost or "127.0.0.1", proxy_port=int(pport))
        server = uvicorn.Server(uvicorn.Config(app, host=host, port=int(port),
                                               log_level="warning", access_log=False))
        tasks.add(asyncio.create_task(server.serve()))
        log.info("machine API on %s (public: %s)", cfg.listen, cfg.public_url)
    try:
        done, _ = await asyncio.wait(tasks, return_when=asyncio.FIRST_COMPLETED)
        for task in done:
            if task.exception():
                raise task.exception()
    finally:
        for task in tasks:
            task.cancel()
        await tg.stop()
        # Remote Control sessions are left running on purpose: restarting the
        # hub must not drop the conversations on the phone.


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="1cmd-hub")
    parser.add_argument("command", choices=["run", "check"], nargs="?", default="run")
    parser.add_argument("--verbose", action="store_true")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.DEBUG if args.verbose else logging.INFO,
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    # Bot token appears in request URLs at INFO.
    logging.getLogger("httpx").setLevel(logging.WARNING)

    cfg: HubConfig | None = None
    err = ""
    try:
        cfg = load()
    except ConfigError as exc:
        err = str(exc)

    if args.command == "check":
        return check(cfg, err)

    if cfg is None:
        print(f"1cmd-hub: {err}", file=sys.stderr)
        return 2
    claude = claude_cli.find_claude(cfg.claude_bin)
    missing = [what for ok, what in (
        (bool(cfg.token), "telegram token"), (claude is not None, "claude CLI"),
        (shutil.which("tmux") is not None, "tmux")) if not ok]
    if missing:
        print("1cmd-hub: missing " + ", ".join(missing) + " (try `1cmd-hub check`)",
              file=sys.stderr)
        return 2
    try:
        asyncio.run(_run(cfg, claude))
    except KeyboardInterrupt:
        pass
    except Exception as exc:
        if type(exc).__name__ == "InvalidToken":
            # The library's message contains the token; do not echo it.
            print("1cmd-hub: Telegram rejected the bot token", file=sys.stderr)
            return 2
        raise
    return 0


if __name__ == "__main__":
    sys.exit(main())
