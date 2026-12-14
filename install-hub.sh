#!/usr/bin/env bash
# 1cmd hub installer.
#
#   curl -fsSL https://1cmd.ai/hub.sh | bash
#
# Asks for one thing (the Telegram bot token), then installs, starts the hub
# and prints a pairing code to send to your bot.  Safe to re-run: it upgrades
# the code and keeps ~/.1cmd/hub.toml.
#
# Optional environment:
#   ONECMD_TELEGRAM_TOKEN   skip the prompt
#   ONECMD_PUBLIC_URL       https:// address of this hub; turns on .join for other machines
#   ONECMD_REF              git branch to install (default: main)
#   ONECMD_SOURCE           pip-installable path/URL instead of GitHub
#   ONECMD_NO_START=1       install and configure only
set -euo pipefail

REF="${ONECMD_REF:-main}"
SRC="${ONECMD_SOURCE:-https://github.com/warlockee/1cmd-ai/archive/refs/heads/${REF}.tar.gz}"
DIR="$HOME/.1cmd"
VENV="$DIR/venv"
CONF="$DIR/hub.toml"

say()  { printf '\033[1m==>\033[0m %s\n' "$*"; }
die()  { printf 'error: %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

# -- prerequisites -------------------------------------------------------------

CLAUDE="$(command -v claude || true)"
[ -n "$CLAUDE" ] || [ ! -x "$HOME/.local/bin/claude" ] || CLAUDE="$HOME/.local/bin/claude"
[ -n "$CLAUDE" ] || die "Claude Code is not installed here. Install it and sign in first:
    curl -fsSL https://claude.ai/install.sh | bash && claude
then run this again."

if ! have tmux; then
  say "Installing tmux"
  SUDO=""; [ "$(id -u)" = 0 ] || SUDO="sudo"
  if   have apt-get; then $SUDO apt-get update -qq && $SUDO apt-get install -y -qq tmux
  elif have dnf;     then $SUDO dnf install -y -q tmux
  elif have yum;     then $SUDO yum install -y -q tmux
  elif have brew;    then brew install tmux
  else die "tmux is required; install it and run this again."; fi
fi

PY=""
for cand in python3.13 python3.12 python3.11 python3; do
  p="$(command -v "$cand" 2>/dev/null || true)"
  case "$p" in ""|"$VENV"/*) continue ;; esac      # never the hub's own environment
  if "$p" -c 'import sys, venv; sys.exit(sys.version_info < (3, 11))' 2>/dev/null; then
    PY="$p"; break
  fi
done
# An environment made by uv has no pip: keep using uv for it.
if [ -x "$VENV/bin/python" ] && ! "$VENV/bin/python" -m pip --version >/dev/null 2>&1; then
  PY=""
fi

# -- install -------------------------------------------------------------------

umask 077
mkdir -p "$DIR"
say "Installing 1cmd into $VENV"
if [ -n "$PY" ]; then
  [ -x "$VENV/bin/python" ] || "$PY" -m venv "$VENV"
  "$VENV/bin/python" -m pip install --quiet --upgrade pip
  "$VENV/bin/python" -m pip install --quiet --upgrade "$SRC"
  # Same version number on a branch still means new code: always replace the package itself.
  "$VENV/bin/python" -m pip install --quiet --no-cache-dir --force-reinstall --no-deps "$SRC"
else
  # No Python 3.11+ on this machine: let uv bring its own.
  have uv || [ -x "$HOME/.local/bin/uv" ] || { say "Installing uv (for a private Python)"; curl -LsSf https://astral.sh/uv/install.sh | sh >/dev/null; }
  UV="$(command -v uv || echo "$HOME/.local/bin/uv")"
  [ -x "$VENV/bin/python" ] || "$UV" venv --quiet --python 3.12 "$VENV"
  "$UV" pip install --quiet --python "$VENV/bin/python" --upgrade "$SRC"
  "$UV" pip install --quiet --python "$VENV/bin/python" --refresh --reinstall --no-deps "$SRC"
fi
HUB="$VENV/bin/1cmd-hub"
[ -x "$HUB" ] || die "install failed: $HUB is missing"

# -- configure -----------------------------------------------------------------

PAIR=""
if [ -f "$CONF" ]; then
  say "Keeping existing $CONF"
else
  TOKEN="${ONECMD_TELEGRAM_TOKEN:-}"
  if [ -z "$TOKEN" ]; then
    { : < /dev/tty; } 2>/dev/null || die "no terminal to ask for the bot token on: run this from an interactive shell, or set ONECMD_TELEGRAM_TOKEN"
    printf 'Telegram bot token (from @BotFather; input hidden): ' > /dev/tty
    IFS= read -rs TOKEN < /dev/tty; printf '\n' > /dev/tty
  fi
  case "$TOKEN" in
    *[!A-Za-z0-9:_-]*|"") die "that does not look like a bot token" ;;
    *:*) ;;
    *) die "that does not look like a bot token" ;;
  esac
  PAIR="$(( $(od -An -N4 -tu4 /dev/urandom | tr -d ' \n') % 900000 + 100000 ))"
  PUB="${ONECMD_PUBLIC_URL:-}"
  case "$PUB" in
    ""|https://*) ;;
    *) die "ONECMD_PUBLIC_URL must start with https://" ;;
  esac
  case "$PUB" in *[!A-Za-z0-9:/._-]*) die "ONECMD_PUBLIC_URL has unexpected characters" ;; esac
  PUBLINE=""; [ -z "$PUB" ] || PUBLINE="public_url = \"$PUB\""
  cat > "$CONF" <<TOML
claude_bin = "$CLAUDE"
pair_code = "$PAIR"
$PUBLINE

[telegram]
token = "$TOKEN"
TOML
  chmod 600 "$CONF"
fi

# -- start ---------------------------------------------------------------------

if [ "${ONECMD_NO_START:-}" != 1 ]; then
  if have systemctl && systemctl --user show-environment >/dev/null 2>&1; then
    say "Starting the hub as a user service"
    mkdir -p "$HOME/.config/systemd/user"
    cat > "$HOME/.config/systemd/user/onecmd-hub.service" <<UNIT
[Unit]
Description=1cmd hub
After=network-online.target
Wants=network-online.target

[Service]
ExecStart=$HUB run
Restart=always
RestartSec=10
# Sessions run in this unit's cgroup: a restart must not kill them (KillMode),
# and one process of theirs running out of memory must not stop them all (OOMPolicy).
KillMode=process
OOMPolicy=continue

[Install]
WantedBy=default.target
UNIT
    systemctl --user daemon-reload
    systemctl --user enable --quiet onecmd-hub
    systemctl --user restart onecmd-hub
    if [ "$(loginctl show-user "$(id -un)" -p Linger 2>/dev/null)" != "Linger=yes" ]; then
      loginctl enable-linger "$(id -un)" 2>/dev/null \
        || echo "note: run 'sudo loginctl enable-linger $(id -un)' so the hub keeps running after you log out"
    fi
  else
    say "No systemd user session; starting the hub in tmux (it will not survive a reboot)"
    tmux kill-session -t =1cmd-hub 2>/dev/null || true
    tmux new-session -d -s 1cmd-hub "$HUB" run
  fi
fi

echo
"$HUB" check || true
echo

# A running service is not enough: make sure the hub actually answers.
if [ "${ONECMD_NO_START:-}" != 1 ] && grep -q '^public_url' "$DIR/hub.toml" 2>/dev/null; then
  if ! "$VENV/bin/python" - "$DIR/hub.toml" <<'PY'
import sys, time, tomllib, urllib.request, urllib.error
cfg = tomllib.load(open(sys.argv[1], "rb"))
host, _, port = str(cfg.get("listen", "127.0.0.1:8787")).rpartition(":")
host = "127.0.0.1" if host in ("", "0.0.0.0") else host.strip("[]")
url, last = f"http://{host}:{port}/agent.py", ""
for _ in range(45):
    try:
        if urllib.request.urlopen(url, timeout=3).status == 200:
            sys.exit(0)
    except urllib.error.HTTPError as e:
        last = f"HTTP {e.code}"
    except Exception as e:
        last = str(e)
    time.sleep(1)
print(f"{url}: {last}")
sys.exit(1)
PY
  then
    echo "FAIL: the hub is running but not answering requests. See: journalctl --user -u onecmd-hub -n 50" >&2
    exit 1
  fi
fi
if [ -n "$PAIR" ]; then
  say "Last step: open Telegram and send your bot this code:  $PAIR"
  echo "    Then:  .add <name> <folder>   e.g.  .add face ~/apps/face"
else
  say "Upgraded. Your bot and sessions are unchanged."
fi
