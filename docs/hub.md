# 1cmd hub

A small always-on server that manages your machines from Telegram and your
phone. Machines run a one-file agent that only dials out to the hub, so machines
behind NAT or a VPN work too. From the hub you get: one-line onboarding, a
resource dashboard, labels, shell commands on chosen machines, ssh to any
machine through the hub, and Claude Code sessions (Remote Control) on the hub
that can reach the whole fleet. It also:

- Keeps one `claude remote-control` server per configured folder alive in tmux,
  restarts it when it dies and reattaches to the same conversation when Claude
  still allows it (about 4 hours).
- Warns you on Telegram a day before the claude.ai login expires.
- Lets you redo the login from your phone: `.login` sends the sign-in link, you
  send back the code.

It only ever calls the official CLI (`claude auth status`, `claude auth login`,
`claude remote-control`). It does not read or copy Claude credentials.

## Setup

Needs Claude Code installed and signed in with a claude.ai account. Then:

```bash
curl -fsSL https://1cmd.ai/hub.sh | bash
```

It asks for one thing, the Telegram bot token (from @BotFather), then installs
into `~/.1cmd`, starts the hub (systemd user service; tmux where there is no
systemd) and prints a 6-digit pairing code.

1. Send that code to your bot. You are now its owner; until then the bot
   answers nobody.
2. `.add face ~/apps/face` — starts a Claude session in that folder (created if
   it is under your home). Because you named the folder, the hub answers Claude's "trust this folder?"
   question itself, and puts a `CLAUDE.md` there explaining `1cmd ls` / `1cmd ssh`
   so the session knows how to reach the machines.
3. Open the Claude app: `face` is under Code.

Re-running the installer upgrades the code and keeps the configuration.
tmux and, if the machine has no Python 3.11+, a private Python (via uv) are
installed for you.

`~/.1cmd/hub.toml` is written by the installer; sessions added with `.add`
live in `~/.1cmd/hub.sqlite`. You can still declare sessions in the file:

```toml
[[session]]
name = "camera"
dir = "/srv/camera"
trust = true                  # answer "Trust this folder?" with yes
```

## Adding machines

Once the hub is up, a machine joins with one pasted line and no questions:

1. Send `.join` to the bot. It replies with
   `curl -fsSL https://<hub>/j/<code> | sh` (works once, for 15 minutes). The
   code is 5 characters; wrong codes are rate-limited (10 per address and 200
   in total per 15 minutes), which is what makes a short code safe.
2. Paste it on the new machine. It needs only `curl` and `python3` (3.8+); no
   root, no open ports, nothing else installed.
3. The machine is named `<place>-<gpu>x<count>` (e.g. `us-p6kx2`, `cn-a800x8`) or
   `<place>-cpu<cores>`; the place is known for cloud machines, otherwise left
   out. `.rename` changes it.
4. The bot tells you it joined, with what it found: GPUs, CPU, memory, disk,
   Docker, cameras. `.machines` lists them; `.forget <name>` removes one.

The machine only makes outbound HTTPS calls to the hub. It keeps a secret of
its own in `~/.1cmd/agent.json`; the hub stores only a digest of it. The bot
tells you when a machine stops checking in and when it comes back.

### Windows machines

Windows joins natively, with the same link. In PowerShell on the machine:

    irm https://<hub>/j/<code> | iex

`.join`, `.invite` and the dashboard show this line next to the `curl` one.
What it does:

- **Python.** Windows has none, so the agent gets a private copy from
  python.org (11 MB, checked against a pinned checksum) in `~\.1cmd\python`.
  Nothing is installed system-wide and a Python you already have is not used
  or changed.
- **Staying up.** The agent is kept running by a scheduled task, "1cmd agent".
  The join asks once for administrator rights (the usual Windows prompt). With
  them the task starts with Windows, before anyone logs in, and the agent has
  administrator rights: that is root, and `1cmd ls` shows `name+admin`.
  Answer No and the task starts when that user logs in, without those rights;
  the hub then reports "login-only" and cannot install software or set up ssh.
  To change it later: `& ~\.1cmd\python\python.exe ~\.1cmd\agent.py service`.
- **Commands** run with PowerShell (`pwsh` 7 when installed, otherwise Windows
  PowerShell 5.1; `1cmd ls --json` says which under "shell"), in the user's
  home, with the exit code of the last command. A change to PATH (something
  just installed) is seen by the next command without restarting anything.
- **ssh.** `1cmd ssh` and scp need an ssh server on the machine. If none is
  running, the hub sets one up when the agent has administrator rights:
  Microsoft's OpenSSH for Windows, from its release page (checked against a
  pinned checksum), in `C:\Program Files\OpenSSH`. It listens on the machine
  itself only (`ListenAddress 127.0.0.1`): the hub reaches it through the
  agent, and nothing new is open to the network. A server that already runs
  is left as it is. `1cmd ssh <machine>` gives cmd.exe, as Windows does.
- **Sleep.** A machine that Windows puts to sleep is offline. The agent
  reports it ("sleeps") and the hub says how to turn it off; it is not changed
  for you.

`1cmd link` works to and from Windows machines (to the agent's own account).
Windows has no rsync; scp works. A task that starts at boot without a stored password cannot use network
shares or saved Windows credentials.

### One machine, one entry

Running a join line again on a machine that is already in does not add a second
one: it keeps its entry, name and labels, and the bot says it joined again. The
hub recognises a machine by the credential it already holds, or, if that was lost
(reinstall, `~/.1cmd` deleted), by a hash of its OS machine id once the old entry
has stopped checking in. Two live machines made from the same disk image share
that id and are kept apart.

### One line for every machine

`.invite` gives a reusable line: every machine that runs it joins straight away,
and the bot tells you which one joined with its hardware. `.invite reset`
replaces the line (the old one stops working), `.invite off` turns it off, and
`.forget <machine>` removes a machine. If you want to approve each machine
yourself instead, set `invite_approval = true` in hub.toml: joins then wait for
the Approve button (or `.approve` / `.deny`).

### Resource dashboard

`.dash` replies with a sign-in link; opening it shows the pool as a board: one
row per machine, every GPU drawn as a cell (orange while computing, grey when
its memory is held but idle, dashed when free), with CPU, memory and disk beside
it and what needs attention named at the top. It refreshes every 10 seconds,
and keeps that browser signed in for 30 days. The link works once, for 10
minutes. `.dash signout` ends every browser session. `.machines` shows the
same usage as one line per machine. Each machine card has its labels with a × to remove one and **+ label** to
add one (e.g. a project name; known labels are suggested); the chips above the
cards filter by label. When a machine's disk passes 90% full the
bot tells you once (again only after it has dropped below 85%).

**Manage** on a machine's row opens its actions: one-click read-only checks (who
is on the GPUs, top by CPU or memory, disk, containers, load and logins), a box
to run any shell command with the output shown under it, the `1cmd ssh` line to
copy, rename, turn commands off or on, and remove. **Run on all shown** does the
same on every online machine the label filter shows. **Add machine** gives the
one-time join line and the reusable one (show, replace, turn off); machines
waiting for approval appear at the top with Approve and Deny.

A signed-in browser can therefore run commands on every machine, like the
Telegram account that owns the bot: use `.dash` only on your own devices, and
`.dash signout` if one is lost. Every free-form command sent from the dashboard,
and every removal, is also reported in the Telegram chat.

Agents report usage with each check-in and replace themselves when the hub
has a newer `agent.py` (verified by SHA-256). A machine that joined before
this existed needs one manual update: `curl -fsSL https://<hub>/update.sh | sh`.

### Running commands

`.run <machine|label|all> <command>` runs a shell command on one machine, on
every machine with a label, or on all of them, and replies with each machine's
exit code and output (the last 16,000 characters). The command runs as the user
the agent runs as, in that user's home directory, with no terminal; the limit
is 60 seconds unless you give `-t <seconds>` (up to 600), after which the whole
process group is stopped.

Machines accept commands by default. `.exec <machine> off` stops the hub from
sending any to that machine. Independently, `python3 ~/.1cmd/agent.py exec off`
on a machine makes its agent refuse them whatever the hub says.

Whoever controls the hub (its host, and the Telegram account that owns the
bot) can run commands on every machine. Protect both accordingly.

### ssh into a machine

On the hub host, `1cmd ssh <machine>` opens an SSH session to any machine (as
the user its agent runs as, unless you write `user@machine`; `1cmd ls` lists them),
including ones behind NAT or a VPN, with no inbound port on the machine: it
tunnels over the agent's own outbound connection to the hub. `1cmd connect
<machine>` is the raw ProxyCommand it uses; put it in `~/.ssh/config` to use
plain `ssh`:

    Host m-*
        ProxyCommand 1cmd connect %n
        # the part after m- is the machine name, e.g. ssh m-hgx-a800-22

The tunnel carries only bytes; the machine's own sshd still authenticates. The
hub creates its own key (`~/.ssh/id_1cmd_fleet`) and `Host m-*` ssh config on
first start, and installs that key on every machine automatically when it joins
or is approved, and again whenever `.exec <machine> on` is sent.
A machine with commands turned off (`.exec <machine> off`) also refuses tunnels.

After installing its key the hub checks that `1cmd ssh` really logs in. If it
does not, it finds out why through the machine's agent (no ssh server, not
listening on 22, root logins forbidden, key logins off, a group-writable home)
and says so in Telegram. Commands keep working either way, so a Claude session
on the hub can fix the cause itself with `1cmd exec`.

The proxy listens on 127.0.0.1 only; a connection to it is already on the hub
host, the trusted control plane.

### Without ssh: `1cmd exec`

`1cmd exec <machine> [-t secs] -- <command>` runs a command through the
machine's agent, like `.run`, from the hub's shell. It needs no ssh at all, so
it is how you (or an agent on the hub) repair a machine whose ssh does not work.
`1cmd run` and the `pool_run` tool fall back to it by themselves when ssh cannot
log in.

### Machine to machine: `1cmd link`

`1cmd link <from> [user@]<to>` (also `.link` in Telegram, and "Let … ssh to" under
Manage on the dashboard) lets one machine ssh to another, set up end to end
through the agents: `<from>` gets a key of its own (`~/.ssh/id_1cmd_peer`), it
is added to `authorized_keys` on `<to>`, `<to>`'s ssh host keys are read on
`<to>` itself and pinned on `<from>`, and `<from>`'s `~/.ssh/config` gets a
`Host <to>` block, so `ssh <to>`, `scp` and `rsync` work there.

Each connection picks its own route
(`ProxyCommand python3 ~/.1cmd/agent.py connect <to> 22 --try <addresses>`):
straight to one of `<to>`'s addresses (its LAN and VPN addresses, and the public
one the hub sees it at) when that address answers with the pinned host key,
otherwise through the hub, which relays across any NAT. An address that answers
with another key is a different machine on another network and is passed over.
A laptop that moves between networks keeps working, and a relayed link becomes
direct by itself once a route exists. The hub relays only for links made this
way, and only in that direction. `user@` picks another account on `<to>` (needs
root there, see below). `1cmd links` lists them; `1cmd unlink <from> <to>`
removes the key and the block again.

### What a restart or an out-of-memory kill takes with it

Nothing but the process concerned. A command sent to a machine (`.run`,
`1cmd exec`, the dashboard) starts in a systemd scope of its own where
`systemd-run` works, so it is not part of the agent's service: it outlives a
restart or update of the agent, and when one process runs out of memory the
kernel ends that process only, not a tmux or the other jobs beside it. The
agent's and the hub's own units carry `KillMode=process` and
`OOMPolicy=continue` for the same reason (systemd's defaults stop the whole
unit and kill its whole cgroup); an agent from before 0.11 adds the two lines
to its unit when it updates. Machine-wide policy above that, such as
systemd-oomd on `user.slice`, is the machine owner's and is not touched.

### How the agent is kept running, and what it warns about

`python3 ~/.1cmd/agent.py service` (the join line runs it) installs the agent
as the best kind of service the machine and user allow: a system service for
root; a systemd user service with lingering; a system service running as the
user when there is no user session to hold one but sudo works; a launchd agent
on macOS. Only when none of these is possible does it run as a plain
background process (started at boot by cron), and it says so, with what an
admin has to allow. Run the command again later to move such an agent into a
real service.

Every agent reports what can go wrong where it runs, and the hub tells you
once per machine (Telegram, and a "Risk" line on the dashboard): `no-service`
for the plain background process, and `oomd:<unit>` when systemd-oomd is set to
kill whole groups at any level above the agent (it would end a tmux and all
its jobs at once under memory pressure). The agent looks at every level of its
cgroup path, not one.

### Root on a machine

The agent does what its user can do. `1cmd ls` shows that user, as `root`,
`name+sudo` (sudo works without a password) or just `name`. For the last kind,
admin work (packages, users, services) needs the one thing only the machine's
owner has, the sudo password, so it is asked for once instead of every time:

    python3 ~/.1cmd/agent.py root on      # on that machine; `root off` undoes it

It asks for the password a single time and writes `/etc/sudoers.d/1cmd-agent`
(checked with `visudo`), after which `sudo -n` works for the agent and for
sessions on the hub. The join line offers the same step when it is run at a
terminal by a user whose sudo needs a password (Enter skips it;
`ONECMD_NO_ROOT=1` never asks). Skip it on machines where the hub should not
have root.

For `.join` to work the hub needs an address machines can reach, with TLS:

```toml
public_url = "https://hub.example.com"
listen = "127.0.0.1:8787"       # default
```

and a TLS proxy in front forwarding `/j/`, `/agent.py`, `/update.sh`, `/api/` and `/dash` (and `/api/tunnel/` with request/response buffering off and a long read timeout), e.g. Caddy: `hub.example.com { reverse_proxy 127.0.0.1:8787 }`.
Plain http is refused except for localhost, because the join token and the
machine secret travel over this address.

## Commands (owner only)

| Command | What it does |
|---|---|
| `.status` | Login state and time left, plus every session |
| `.sessions` | Sessions only |
| `.login` | Start a re-login; your next message is taken as the code |
| `.cancel` | Abandon a login in progress |
| `.join` | One line to paste on a new machine |
| `.invite` / `.invite reset` / `.invite off` | Reusable join line for any number of machines |
| `.approve <machine>` / `.deny <machine>` | Answer a join request, only with `invite_approval = true` |
| `.dash` / `.dash signout` | Sign-in link for the web dashboard; end all browser sessions |
| `.machines` | Machines in this hub, online state, hardware |
| `.run [-t secs] <machine\|label\|all> <command>` | Run a shell command and get the output |
| `.exec <machine> on\|off` | Allow or forbid commands on a machine (default on) |
| `.link <from> [user@]<to>` | Let one machine ssh to another; `.unlink` undoes it, `.links` lists |
| `.rename <machine> <new name>` | Rename a machine |
| `.label <machine> <label>...` / `.unlabel ...` | Group machines (e.g. `company`, `home`); `.machines <label>` and the dashboard filter by label |
| `.forget <machine>` | Remove a machine |
| `.add <name> <folder>` | New session in that folder |
| `.remove <name>` | Stop and forget a session added with `.add` (folder untouched) |
| `.mode <name> <mode>` | Permission mode for a session, e.g. `bypassPermissions` (no prompts at all) |
| `.restart <name>` | Restart one session (fresh conversation) |
| `.screen <name>` | Show what is on that session's terminal (`login` works too) |
| `.keys <name> <text>` | Type text + Enter into it, e.g. to answer a prompt |

## Notes

- Sessions keep running when the hub itself restarts; it adopts them.
- A session that exits three times right after starting is left alone and
  reported, with the last lines of its screen.
- `ANTHROPIC_API_KEY` and `CLAUDE_CODE_OAUTH_TOKEN` are removed from the
  environment of everything the hub starts: with either set, Claude ignores
  the claude.ai login and Remote Control cannot start.
- The login relay depends on what `claude auth login` prints (a sign-in URL,
  then a "Paste code" prompt). If an update changes that, `.login` reports the
  raw screen and `.screen login` / `.keys login <code>` still work.

## The pool, for agents

On the hub host, `1cmd` describes every joined machine as one pool of compute,
so an agent (or you) can see what is free and run on a chosen machine.

| Command | What it does |
|---|---|
| `1cmd ls [label] [--json]` | Free GPUs and their memory, CPU, free memory and disk, labels |
| `1cmd run --on <machine> [--gpu 0,1] -- <command>` | Run there; `--gpu` sets `CUDA_VISIBLE_DEVICES` |
| `1cmd mcp` | The same as MCP tools on stdio: `pool_list`, `pool_run` |

Usage is as of each machine's last check-in (every 30 s). There is no scheduler
on purpose: you, or the agent you instruct, name the machine and the GPUs.

GPUs are NVIDIA cards (read with `nvidia-smi`) and AMD cards with 2 GB of their
own memory or more (read from the `amdgpu` driver on Linux, from DirectX and the
performance counters on Windows; no AMD tool is needed). An AMD card has no
temperature on Windows. `--gpu` only sets `CUDA_VISIBLE_DEVICES`, which NVIDIA
and ROCm programs read; other AMD programs choose their card themselves.

The hub registers the MCP server with Claude Code on its own host. For any
other MCP client on the hub, the command is `~/.1cmd/venv/bin/1cmd mcp`. Each
session folder gets a `CLAUDE.md` and an `AGENTS.md` describing these commands.

## Disk

The hub cleans up after itself every 10 minutes: Claude's leftover installer
downloads, Claude versions other than the one in use, uv's package cache, and
conversation transcripts older than 30 days. If the disk is over 85% full it also
removes transcripts older than 3 days and tells you in Telegram; over 90% after
cleaning, it warns you that something else is using the space. System logs are
outside the hub's reach: cap them once with
`printf '[Journal]\nSystemMaxUse=200M\n' | sudo tee /etc/systemd/journald.conf.d/1cmd.conf && sudo systemctl restart systemd-journald`.
