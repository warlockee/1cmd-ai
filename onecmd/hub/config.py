"""Hub configuration: ~/.1cmd/hub.toml (override with $ONECMD_HUB_CONFIG).

    claude_bin = "/usr/local/bin/claude"     # optional
    owner_id = 123456789                      # optional; else first user to message
    pair_code = "482913"                      # optional; then the first message must be this code

    public_url = "https://hub.example.com"    # optional; enables .join for other machines
    listen = "127.0.0.1:8787"                 # optional; hub API behind your TLS proxy

    [telegram]
    token = "123:ABC"                         # or $ONECMD_TELEGRAM_TOKEN

    [[session]]
    name = "face"                             # shown in the Claude app
    dir = "~/apps/face"
    permission_mode = "default"               # optional
    trust = true                              # optional: answer Claude's "Trust this folder?" with yes
"""
from __future__ import annotations

import os
import tomllib
from dataclasses import dataclass, field
from pathlib import Path

from onecmd.hub import tmuxctl

DEFAULT_DIR = Path.home() / ".1cmd"
PERMISSION_MODES = {"acceptEdits", "auto", "bypassPermissions", "default", "dontAsk", "plan"}


class ConfigError(ValueError):
    pass


@dataclass(frozen=True)
class SessionSpec:
    name: str
    dir: str
    permission_mode: str | None = None
    trust: bool = False


@dataclass(frozen=True)
class HubConfig:
    token: str
    sessions: tuple[SessionSpec, ...] = ()
    claude_bin: str | None = None
    owner_id: int | None = None
    pair_code: str | None = None      # until there is an owner, only this message is accepted
    public_url: str | None = None     # how machines reach this hub, e.g. https://hub.example.com
    listen: str = "127.0.0.1:8787"    # where the hub API listens (put TLS in front)
    invite_approval: bool = False     # True: machines joining with .invite wait for .approve
    state_dir: Path = field(default=DEFAULT_DIR)


def config_path() -> Path:
    return Path(os.environ.get("ONECMD_HUB_CONFIG") or DEFAULT_DIR / "hub.toml")


def parse(data: dict, *, env: dict[str, str] | None = None,
          check_dirs: bool = True) -> HubConfig:
    env = os.environ if env is None else env
    token = env.get("ONECMD_TELEGRAM_TOKEN") or (data.get("telegram") or {}).get("token") or ""
    if not isinstance(token, str):
        raise ConfigError("telegram.token must be a string")

    sessions: list[SessionSpec] = []
    seen: set[str] = set()
    for raw in data.get("session") or []:
        name = raw.get("name")
        if not isinstance(name, str) or not tmuxctl.valid_name(name):
            raise ConfigError(f"session name {name!r}: use a-z, 0-9, - and _ (max 32)")
        if name in seen or name == "login":
            raise ConfigError(f"session name {name!r} is duplicated or reserved")
        seen.add(name)
        d = raw.get("dir")
        if not isinstance(d, str) or not d:
            raise ConfigError(f"session {name}: dir is required")
        d = os.path.abspath(os.path.expanduser(d))
        if check_dirs and not os.path.isdir(d):
            raise ConfigError(f"session {name}: {d} is not a directory")
        mode = raw.get("permission_mode")
        if mode is not None and mode not in PERMISSION_MODES:
            raise ConfigError(f"session {name}: unknown permission_mode {mode!r}")
        trust = raw.get("trust", False)
        if not isinstance(trust, bool):
            raise ConfigError(f"session {name}: trust must be true or false")
        sessions.append(SessionSpec(name=name, dir=d, permission_mode=mode, trust=trust))

    owner = data.get("owner_id")
    if owner is not None and not isinstance(owner, int):
        raise ConfigError("owner_id must be a number")
    claude_bin = data.get("claude_bin")
    if claude_bin is not None and not isinstance(claude_bin, str):
        raise ConfigError("claude_bin must be a string")
    pair = data.get("pair_code")
    if pair is not None:
        pair = str(pair)
        if len(pair) < 6:
            raise ConfigError("pair_code must be at least 6 characters")
    public_url = data.get("public_url")
    if public_url is not None:
        from urllib.parse import urlsplit
        u = urlsplit(str(public_url))
        local = u.hostname in ("localhost", "127.0.0.1", "::1")
        if u.scheme not in ("https", "http") or not u.hostname or (u.scheme == "http" and not local):
            raise ConfigError("public_url must be an https:// address "
                              "(join tokens and machine secrets travel over it)")
        public_url = str(public_url).rstrip("/")
    listen = str(data.get("listen", "127.0.0.1:8787"))
    host, _, port = listen.rpartition(":")
    if not host or not port.isdigit():
        raise ConfigError("listen must look like 127.0.0.1:8787")
    invite_approval = data.get("invite_approval", False)
    if not isinstance(invite_approval, bool):
        raise ConfigError("invite_approval must be true or false")
    return HubConfig(token=token, sessions=tuple(sessions),
                     claude_bin=claude_bin, owner_id=owner, pair_code=pair,
                     public_url=public_url, listen=listen, invite_approval=invite_approval)


def load(path: Path | None = None) -> HubConfig:
    path = path or config_path()
    try:
        with open(path, "rb") as f:
            data = tomllib.load(f)
    except FileNotFoundError:
        raise ConfigError(f"no config file at {path}") from None
    except tomllib.TOMLDecodeError as exc:
        raise ConfigError(f"{path}: {exc}") from None
    return parse(data)


# -- sessions added from chat (kept in the state store, not in hub.toml) -------

SESSIONS_KEY = "hub.sessions"


def stored_sessions(store) -> tuple[SessionSpec, ...]:
    import json
    try:
        rows = json.loads(store.get(SESSIONS_KEY) or "[]")
    except ValueError:
        return ()
    out = []
    for r in rows:
        try:
            if tmuxctl.valid_name(r["name"]) and os.path.isabs(r["dir"]):
                out.append(SessionSpec(name=r["name"], dir=r["dir"],
                                       permission_mode=r.get("permission_mode"),
                                       trust=bool(r.get("trust", False))))
        except (KeyError, TypeError):
            continue
    return tuple(out)


def save_sessions(store, specs) -> None:
    import json
    store.set(SESSIONS_KEY, json.dumps([
        {"name": s.name, "dir": s.dir, "permission_mode": s.permission_mode, "trust": s.trust}
        for s in specs]))


def resolve_session_dir(raw: str, home: str | None = None) -> str:
    """Absolute path for a folder named in chat.  Creates it only under $HOME."""
    home = os.path.realpath(home or os.path.expanduser("~"))
    raw = raw.strip()
    if not raw:
        raise ConfigError("folder is required")
    if raw == "~" or raw.startswith("~/"):
        path = os.path.join(home, raw[2:])
    else:
        path = raw if os.path.isabs(raw) else os.path.join(home, raw)
    path = os.path.realpath(path)
    if os.path.isdir(path):
        return path
    if os.path.exists(path):
        raise ConfigError(f"{path} is not a folder")
    if os.path.commonpath([home, path]) != home:
        raise ConfigError(f"{path} does not exist (folders are only created under {home})")
    os.makedirs(path, exist_ok=True)
    return path
