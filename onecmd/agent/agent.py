#!/usr/bin/env python3
"""1cmd machine agent.  Single file, standard library only (Python 3.8+).

  agent.py join <hub_url> <token>    enrol this machine with a one-time token
  agent.py run [--once]              report to the hub (heartbeat + inventory)
  agent.py inventory                 print what would be reported
  agent.py metrics                   print current usage as reported
  agent.py exec off|on               refuse / accept commands sent from the hub
  agent.py service                   run the agent as a service (systemd, launchd,
                                     a Windows scheduled task), the best kind this
                                     machine and user allow
  agent.py root on|off               let the agent use sudo without a password
                                     (asks for yours once; off takes it back)
  agent.py connect <machine> [port] [--try <addr,addr>]
                                     bytes on stdio to a port on another machine
                                     (ssh ProxyCommand): straight to one of the
                                     addresses when it answers with that machine's
                                     host key, otherwise relayed by the hub; only
                                     to machines the hub owner linked this one to

The hub owner can run shell commands on this machine as the user the agent
runs as (sh; PowerShell on Windows).  `agent.py exec off` turns that off locally (file ~/.1cmd/no-exec).

While running, the agent replaces itself with the hub's current agent.py when
the hub announces a different one (checked by SHA-256 before it is installed).

Only outbound HTTPS to the hub; nothing listens on this machine.
State: ~/.1cmd/agent.json (mode 600) holds the hub URL and this machine's secret.
"""
import glob
import hashlib
import http.client
import json
import os
import platform
import re
import shutil
import socket
import signal
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request

VERSION = "0.17"
STATE = os.path.join(os.path.expanduser("~"), ".1cmd", "agent.json")
NO_EXEC = os.path.join(os.path.expanduser("~"), ".1cmd", "no-exec")
MAX_OUTPUT = 16000
MAX_PARALLEL = 4
_jobs_running = 0
_tunnels_open = 0
_jobs_lock = threading.Lock()
INVENTORY_EVERY = 3600      # resend inventory at least this often (seconds)
WIN = os.name == "nt"
DIR = os.path.dirname(STATE)
_NOWIN = {"creationflags": 0x08000000} if WIN else {}      # Windows: no console window for a child
UPDATED = 75                # exit code on Windows: a new agent.py is in place, start it


def _run(cmd, timeout=10):
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, stdin=subprocess.DEVNULL,
                           timeout=timeout, universal_newlines=True, errors="replace", **_NOWIN)
        return p.stdout if p.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _mem_mb():
    if WIN:
        return _win_mem()[0]
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) // 1024
    except OSError:
        pass
    out = _run(["sysctl", "-n", "hw.memsize"])
    return int(out.strip()) // (1024 * 1024) if out.strip().isdigit() else 0


def _os_name():
    if WIN:
        return ("Windows %s %s" % (platform.release(), platform.win32_edition() or "")).strip()
    try:
        with open("/etc/os-release") as f:
            for line in f:
                if line.startswith("PRETTY_NAME="):
                    return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return "%s %s" % (platform.system(), platform.release())


# AMD cards have no tool that is always there, so the agent reads the system itself:
# the amdgpu driver's files on Linux, the registry and performance counters on Windows.
AMD = 0x1002
MIN_VRAM_MB = 2048            # below this it is the graphics inside a CPU, not a card to give work to
_pci_names = {}


def _read(path):
    try:
        with open(path) as f:
            return f.read().strip()
    except OSError:
        return ""


def _int(text):
    try:
        return int(text)
    except (TypeError, ValueError):
        return None


def _pci_name(slot, device):
    """'AMD Radeon RX 7600' from lspci's 'Navi 33 [Radeon RX 7600/7600 XT/...]'."""
    if slot not in _pci_names:
        fields = re.findall(r'"([^"]*)"', _run(["lspci", "-mm", "-s", slot]) if shutil.which("lspci") else "")
        inside = re.search(r"\[([^\]]+)\]", fields[2]) if len(fields) > 2 else None
        _pci_names[slot] = "AMD " + (inside.group(1).split("/")[0].strip() if inside
                                     else "Radeon " + device.replace("0x", ""))
    return _pci_names[slot]


def _amd_linux(root="/sys/class/drm"):
    cards = []
    for d in glob.glob(os.path.join(root, "card*")):
        n = _int(os.path.basename(d)[4:])              # card0, not card0-HDMI-A-1
        dev = os.path.join(d, "device")
        total = (_int(_read(os.path.join(dev, "mem_info_vram_total"))) or 0) // 2 ** 20
        try:
            vendor = int(_read(os.path.join(dev, "vendor")), 16)
        except ValueError:
            vendor = 0
        if n is None or vendor != AMD or total < MIN_VRAM_MB:
            continue
        used = _int(_read(os.path.join(dev, "mem_info_vram_used")))
        temp = next((_int(_read(t)) for t in sorted(glob.glob(os.path.join(dev, "hwmon", "hwmon*", "temp1_input")))), None)
        cards.append((n, {"name": _pci_name(os.path.basename(os.path.realpath(dev)), _read(os.path.join(dev, "device"))),
                          "vram_mb": total, "util": _int(_read(os.path.join(dev, "gpu_busy_percent"))),
                          "mem_used_mb": used // 2 ** 20 if used is not None else None,
                          "temp_c": temp // 1000 if temp is not None else None}))
    return [c for _, c in sorted(cards, key=lambda x: x[0])]


def _amd(usage=False):
    """AMD graphics cards here: name, vram_mb and (with *usage*) util, mem_used_mb, temp_c."""
    try:
        if WIN:
            return _amd_windows(usage)
        return _amd_linux() if sys.platform.startswith("linux") else []
    except Exception:                                   # a driver's odd file must not stop the check-in
        return []


def _wsl_path(lib="/usr/lib/wsl/lib"):
    """WSL keeps nvidia-smi in a directory only login shells have on PATH; add it, for the commands run here too."""
    path = os.environ.get("PATH", "")
    if not WIN and os.path.isfile(os.path.join(lib, "nvidia-smi")) and lib not in path.split(":"):
        os.environ["PATH"] = (path + ":" if path else "") + lib


def _gpus():
    return _nvidia_gpus() + [{"name": c["name"], "vram_mb": c["vram_mb"], "vendor": "amd"} for c in _amd()]


def _nvidia_gpus():
    if not shutil.which("nvidia-smi"):
        return []
    out = _run(["nvidia-smi", "--query-gpu=name,memory.total",
                "--format=csv,noheader,nounits"])
    gpus = []
    for line in out.splitlines():
        parts = [p.strip() for p in line.split(",")]
        if len(parts) == 2 and parts[1].isdigit():
            gpus.append({"name": parts[0], "vram_mb": int(parts[1])})
    return gpus


_region = None


def _cloud_region():
    """The AWS region this machine runs in, or "" (asked once, ~1 s at most)."""
    global _region
    if _region is not None:
        return _region
    _region = ""
    base = "http://169.254.169.254/latest/"
    try:
        req = urllib.request.Request(base + "api/token", method="PUT",
                                     headers={"X-aws-ec2-metadata-token-ttl-seconds": "60"})
        token = urllib.request.urlopen(req, timeout=0.5).read().decode()
        req = urllib.request.Request(base + "meta-data/placement/region",
                                     headers={"X-aws-ec2-metadata-token": token})
        r = urllib.request.urlopen(req, timeout=0.5).read().decode().strip()
        if r.replace("-", "").isalnum() and len(r) < 32:
            _region = r
    except Exception:
        pass
    return _region


def _machine_uid():
    """A stable id for this machine: a hash of the OS machine id, never the id itself."""
    if WIN:
        try:
            import winreg
            with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\Cryptography", 0,
                                winreg.KEY_READ | winreg.KEY_WOW64_64KEY) as k:
                raw = str(winreg.QueryValueEx(k, "MachineGuid")[0]).strip()
        except OSError:
            raw = ""
        return hashlib.sha256(("1cmd:" + raw).encode()).hexdigest()[:32] if raw else ""
    for path in ("/etc/machine-id", "/var/lib/dbus/machine-id"):
        try:
            with open(path) as f:
                raw = f.read().strip()
        except OSError:
            continue
        if raw:
            return hashlib.sha256(("1cmd:" + raw).encode()).hexdigest()[:32]
    return ""


def inventory():
    try:
        disk = shutil.disk_usage(os.path.expanduser("~"))
        disk_free_gb, disk_total_gb = disk.free // 2**30, disk.total // 2**30
    except OSError:
        disk_free_gb = disk_total_gb = 0
    docker = _run(["docker", "version", "--format", "{{.Server.Version}}"]).strip()
    return {
        "hostname": socket.gethostname(),
        "os": _os_name(),
        "arch": platform.machine(),
        "cpus": os.cpu_count() or 0,
        "mem_mb": _mem_mb(),
        "disk_free_gb": disk_free_gb,
        "disk_total_gb": disk_total_gb,
        "gpus": _gpus(),
        "docker": docker,
        "video_devices": sorted(glob.glob("/dev/video*")),
        "user": _login_env().get("USER", ""),
        "shell": _win_shell(os.environ.get("PATH", ""))[0] if WIN else "sh",   # what commands are run with
        "root": _root_state(),
        "risks": _risks(),
        "agent": VERSION,
        "cloud_region": _cloud_region(),
        "machine_uid": _machine_uid(),
    }


_prev_cpu = None


def _cpu_percent():
    """CPU busy % since the previous call (Linux); load average otherwise."""
    global _prev_cpu
    try:
        if WIN:
            idle, total = _win_cpu_times()
        else:
            with open("/proc/stat") as f:
                parts = [int(x) for x in f.readline().split()[1:9]]
            idle, total = parts[3] + parts[4], sum(parts)
        prev, _prev_cpu = _prev_cpu, (idle, total)
        if prev and total > prev[1]:
            return round(100.0 * (1 - (idle - prev[0]) / float(total - prev[1])), 1)
    except (OSError, ValueError, IndexError):
        pass
    try:
        return round(min(100.0, 100.0 * os.getloadavg()[0] / (os.cpu_count() or 1)), 1)
    except (OSError, AttributeError):
        return None


def _mem_used_mb():
    if WIN:
        total, avail = _win_mem()
        return total - avail if total else None
    total = avail = None
    try:
        with open("/proc/meminfo") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    total = int(line.split()[1]) // 1024
                elif line.startswith("MemAvailable:"):
                    avail = int(line.split()[1]) // 1024
    except OSError:
        return None
    return total - avail if total is not None and avail is not None else None


def _gpu_metrics():
    out = _nvidia_metrics()
    for c in _amd(usage=True):                          # after NVIDIA's, in the order of the inventory
        out.append({"index": len(out), "util": c["util"], "mem_used_mb": c["mem_used_mb"],
                    "mem_total_mb": c["vram_mb"], "temp_c": c["temp_c"]})
    return out


def _nvidia_metrics():
    if not shutil.which("nvidia-smi"):
        return []
    out = _run(["nvidia-smi", "--query-gpu=index,utilization.gpu,memory.used,memory.total,temperature.gpu",
                "--format=csv,noheader,nounits"])
    gpus = []
    for line in out.splitlines():
        p = [x.strip() for x in line.split(",")]
        if len(p) != 5:
            continue

        def num(v):
            try:
                return int(float(v))
            except ValueError:
                return None
        gpus.append({"index": num(p[0]), "util": num(p[1]), "mem_used_mb": num(p[2]),
                     "mem_total_mb": num(p[3]), "temp_c": num(p[4])})
    return gpus


def metrics():
    try:
        disk = shutil.disk_usage(os.path.expanduser("~"))
        disk_used_gb, disk_total_gb = (disk.total - disk.free) // 2**30, disk.total // 2**30
    except OSError:
        disk_used_gb = disk_total_gb = None
    return {
        "cpu": _cpu_percent(),
        "mem_used_mb": _mem_used_mb(),
        "mem_total_mb": _mem_mb(),
        "disk_used_gb": disk_used_gb,
        "disk_total_gb": disk_total_gb,
        "gpus": _gpu_metrics(),
    }


def _self_path():
    return os.path.abspath(__file__)


def _self_sha():
    try:
        with open(_self_path(), "rb") as f:
            return hashlib.sha256(f.read()).hexdigest()
    except OSError:
        return ""


_last_update_try = 0.0


def _maybe_update(hub, want):
    """Install the hub's agent.py if it differs from this file, then re-exec.

    The new file must (1) match the checksum the hub announced and (2) prove
    itself on this machine by completing one real check-in before it replaces
    the running one.  A build that cannot start or cannot reach the hub is
    never installed, so a bad release cannot cut a machine off.  The previous
    file is kept as agent.py.bak.
    """
    global _last_update_try
    if not want or want == _self_sha() or time.time() - _last_update_try < 3600:
        return
    _last_update_try = time.time()
    path = _self_path()
    tmp = path + ".new"
    try:
        req = urllib.request.Request(hub + "/agent.py", headers={"User-Agent": "1cmd-agent/" + VERSION})
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = resp.read(1024 * 1024)
        if hashlib.sha256(data).hexdigest() != want:
            return
        with open(tmp, "wb") as f:
            f.write(data)
        trial = subprocess.run([sys.executable, tmp, "run", "--once"], timeout=180, stdin=subprocess.DEVNULL,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, **_NOWIN)
        if trial.returncode != 0:
            os.remove(tmp)
            return
        try:
            shutil.copyfile(path, path + ".bak")
        except OSError:
            pass
        os.replace(tmp, path)
    except Exception:
        try:
            os.remove(tmp)
        except OSError:
            pass
        return
    if WIN:                                   # no exec in place here: end, and be started again
        if not os.environ.get("ONECMD_SERVICE"):
            subprocess.Popen([sys.executable, path, "run"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                             stderr=subprocess.DEVNULL, close_fds=True, creationflags=0x00000008 | 0x00000200)
        os._exit(UPDATED)
    os.execv(sys.executable, [sys.executable, path, "run"])


def _post(url, body, auth=None, timeout=30):
    data = json.dumps(body).encode()
    req = urllib.request.Request(url, data=data, method="POST",
                                 headers={"Content-Type": "application/json",
                                          "User-Agent": "1cmd-agent/" + VERSION})
    if auth:
        req.add_header("Authorization", "Bearer " + auth)
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return json.loads(resp.read().decode() or "{}")


def _load():
    with open(STATE) as f:
        return json.load(f)


def _save(state):
    os.makedirs(os.path.dirname(STATE), mode=0o700, exist_ok=True)
    tmp = STATE + ".tmp"
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        json.dump(state, f)
    os.replace(tmp, STATE)


def _login_env():
    """The environment a login of this user would have: HOME, USER, LOGNAME, SHELL.

    A system service starts with almost none of these (systemd gives a root
    service no HOME), and without HOME the shell leaves ~ unexpanded, so
    `mkdir ~/.ssh` would create a directory literally named "~".
    """
    env = dict(os.environ)
    try:
        import pwd
        pw = pwd.getpwuid(os.getuid())
        env.setdefault("HOME", pw.pw_dir)
        env.setdefault("USER", pw.pw_name)
        env.setdefault("LOGNAME", pw.pw_name)
        env.setdefault("SHELL", pw.pw_shell or "/bin/sh")
    except (ImportError, KeyError):
        env.setdefault("HOME", os.path.expanduser("~"))
        env.setdefault("USER", env.get("USERNAME", ""))
    return env


SUDOERS = "/etc/sudoers.d/1cmd-agent"
ROOT_MARK = os.path.join(os.path.dirname(STATE), "root-check")
_root_seen = None                     # (state, checked at, mtime of ROOT_MARK)


def _root_state():
    """"root" (the agent is root), "sudo" (sudo works without a password) or "".

    Asked of sudo rarely (it can leave a line in the auth log): at start, every
    six hours, and right after `agent.py root on|off` touches ROOT_MARK.
    """
    global _root_seen
    if WIN:
        return "admin" if _win_elevated() else ""
    if os.getuid() == 0:
        return "root"
    try:
        mark = os.path.getmtime(ROOT_MARK)
    except OSError:
        mark = 0
    if _root_seen and _root_seen[2] == mark and time.time() - _root_seen[1] < 6 * 3600:
        return _root_seen[0]
    try:
        ok = subprocess.run(["sudo", "-n", "true"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                            stderr=subprocess.DEVNULL, timeout=10).returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    _root_seen = ("sudo" if ok else "", time.time(), mark)
    return _root_seen[0]


def cmd_root(flag):
    """Give (or take back) password-free sudo for this user, so the hub can do admin work here."""
    user = _login_env().get("USER", "")
    if WIN:
        print("1cmd: on Windows the agent has administrator rights when it was installed with them.\n"
              "Run in a PowerShell window, and say Yes to the prompt:  & '%s' '%s' service"
              % (sys.executable, _self_path()))
        return 0 if _win_elevated() else 1
    if os.getuid() == 0:
        print("1cmd: the agent here already runs as root; nothing to do")
        return 0
    if flag == "on":
        if _root_state() == "sudo":
            print("1cmd: sudo already works without a password here; nothing to do")
            return 0
        rule = "%s ALL=(ALL) NOPASSWD:ALL\n" % user
        script = ('umask 337; printf "%s" "$1" > "$2.tmp" && visudo -cf "$2.tmp" >/dev/null '
                  '&& mv "$2.tmp" "$2" || { rm -f "$2.tmp"; exit 1; }')
        argv = ["sh", "-c", script, "sh", rule, SUDOERS]
        what = "admin tasks from the hub will work on this machine"
    else:
        argv = ["rm", "-f", SUDOERS]
        what = "the agent can no longer use sudo without a password"
    import getpass
    try:
        pw = getpass.getpass("1cmd: sudo password for %s, asked once (Enter to skip): " % user)
    except (EOFError, KeyboardInterrupt, OSError):
        pw = ""
    if not pw:
        print("1cmd: skipped. Later: python3 %s root %s" % (_self_path(), flag))
        return 1
    try:
        r = subprocess.run(["sudo", "-S", "-k", "-p", ""] + argv, input=(pw + "\n").encode(),
                           stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=60)
    except (OSError, subprocess.SubprocessError) as e:
        print("1cmd: could not run sudo: %s" % e, file=sys.stderr)
        return 1
    if r.returncode != 0:
        print("1cmd: sudo refused (%s)" % (r.stderr.decode("utf-8", "replace").strip().splitlines() or ["wrong password?"])[-1],
              file=sys.stderr)
        return 1
    try:
        os.makedirs(os.path.dirname(ROOT_MARK), mode=0o700, exist_ok=True)
        with open(ROOT_MARK, "w") as f:
            f.write(str(time.time()))
    except OSError:
        pass
    if flag == "on" and shutil.which("loginctl"):      # a user service must outlive the login it came from
        subprocess.run(["sudo", "-n", "loginctl", "enable-linger", user], stdin=subprocess.DEVNULL,
                       stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
    print("1cmd: done; %s. Undo: python3 %s root %s" % (what, _self_path(), "off" if flag == "on" else "on"))
    return 0


UNIT_WANTS = ("KillMode=process", "OOMPolicy=continue")


def _unit_path():
    if os.getuid() == 0:
        return "/etc/systemd/system/onecmd-agent.service"
    return os.path.join(_login_env()["HOME"], ".config", "systemd", "user", "onecmd-agent.service")


def _protect_unit(path=None, reload=True):
    """Make sure this agent's own service never takes what it started down with it.

    systemd's defaults for a service are "one process of it was OOM-killed:
    stop the whole unit" and "the unit stops: kill everything in its cgroup",
    so one job running out of memory, or a restart of the agent, would end
    every other job and any tmux started through it.  Units written before
    0.11 lack the two lines; add them here.  True when the file was changed.
    """
    if path is None:
        if not os.environ.get("INVOCATION_ID"):       # not started by systemd
            return False
        path = _unit_path()
    try:
        with open(path) as f:
            lines = f.read().splitlines()
    except OSError:
        return False
    if "[Service]" not in lines or all(w in lines for w in UNIT_WANTS):
        return False
    keys = tuple(w.split("=")[0] + "=" for w in UNIT_WANTS)
    lines = [l for l in lines if not l.strip().startswith(keys)]
    at = lines.index("[Service]") + 1
    lines[at:at] = list(UNIT_WANTS)
    try:
        tmp = path + ".new"
        with open(tmp, "w") as f:
            f.write("\n".join(lines) + "\n")
        os.replace(tmp, path)
    except OSError:
        return False
    if reload:
        _run(["systemctl"] + ([] if os.getuid() == 0 else ["--user"]) + ["daemon-reload"], timeout=30)
    return True


LAUNCHD = "ai.1cmd.agent"


def _sh(argv, timeout=60):
    """Run quietly; True when it exits 0."""
    try:
        return subprocess.run(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                              stderr=subprocess.DEVNULL, timeout=timeout, **_NOWIN).returncode == 0
    except (OSError, subprocess.SubprocessError):
        return False


def _unit_text(user=None, wanted="default.target"):
    env = _login_env()
    lines = ["[Unit]", "Description=1cmd machine agent", "After=network-online.target",
             "Wants=network-online.target", "", "[Service]"]
    if user:
        lines.append("User=" + user)
    lines += ["Environment=HOME=" + env["HOME"], "ExecStart=%s %s run" % (sys.executable, _self_path()),
              "Restart=on-failure", "RestartSec=10"] + list(UNIT_WANTS) + ["", "[Install]", "WantedBy=" + wanted, ""]
    return "\n".join(lines)


def _stop_strays():
    """End agents of this user started outside the service about to be installed."""
    _sh(["pkill", "-u", str(os.getuid()), "-f", _self_path() + " run"])
    if shutil.which("crontab"):
        try:
            old = subprocess.run(["crontab", "-l"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                 timeout=20).stdout.decode()
            keep = [l for l in old.splitlines() if "1cmd/agent.py run" not in l]
            if len(keep) != len(old.splitlines()):
                subprocess.run(["crontab", "-"], input=("\n".join(keep) + "\n").encode(), timeout=20)
        except (OSError, subprocess.SubprocessError):
            pass


def cmd_service():
    """Run the agent as the best kind of service this machine and user allow.

    Used by the join line, and by hand later (after `root on`, or once an
    admin enabled lingering) to move an agent that runs unprotected into one.
    """
    if WIN:
        return _win_service()
    env = _login_env()
    user, home, uid = env["USER"], env["HOME"], os.getuid()
    me, log_path = _self_path(), os.path.join(os.path.dirname(STATE), "agent.log")
    if platform.system() == "Darwin":
        plist = os.path.join(home, "Library", "LaunchAgents", LAUNCHD + ".plist")
        os.makedirs(os.path.dirname(plist), exist_ok=True)
        import plistlib
        with open(plist, "wb") as f:
            plistlib.dump({"Label": LAUNCHD, "ProgramArguments": [sys.executable, me, "run"], "RunAtLoad": True,
                           "KeepAlive": True, "StandardOutPath": log_path, "StandardErrorPath": log_path}, f)
        for domain in ("gui/%d" % uid, "user/%d" % uid):
            _sh(["launchctl", "bootout", domain + "/" + LAUNCHD])
        for domain in ("gui/%d" % uid, "user/%d" % uid):
            _stop_strays()
            if _sh(["launchctl", "bootstrap", domain, plist]):
                print("1cmd: the agent runs as a launchd service (%s); it starts again at login" % domain)
                return 0
        os.remove(plist)
    elif shutil.which("systemctl"):
        if uid != 0 and "XDG_RUNTIME_DIR" not in os.environ and os.path.isdir("/run/user/%d" % uid):
            os.environ["XDG_RUNTIME_DIR"] = "/run/user/%d" % uid
        user_unit = os.path.join(home, ".config", "systemd", "user", "onecmd-agent.service")
        system_unit = "/etc/systemd/system/onecmd-agent.service"
        if uid == 0:
            with open(system_unit, "w") as f:
                f.write(_unit_text(wanted="multi-user.target"))
            _stop_strays()
            if _sh(["systemctl", "daemon-reload"]) and _sh(["systemctl", "enable", "onecmd-agent"]) \
                    and _sh(["systemctl", "restart", "onecmd-agent"]):
                print("1cmd: the agent runs as a system service")
                return 0
        elif _sh(["systemctl", "--user", "show-environment"]):
            os.makedirs(os.path.dirname(user_unit), exist_ok=True)
            with open(user_unit, "w") as f:
                f.write(_unit_text())
            _stop_strays()
            if _sh(["systemctl", "--user", "daemon-reload"]) and _sh(["systemctl", "--user", "enable", "onecmd-agent"]) \
                    and _sh(["systemctl", "--user", "restart", "onecmd-agent"]):
                print("1cmd: the agent runs as a user service")
                if not ("Linger=yes" in _run(["loginctl", "show-user", user, "-p", "Linger"])
                        or _sh(["loginctl", "enable-linger", user])
                        or _sh(["sudo", "-n", "loginctl", "enable-linger", user])):
                    print("1cmd: it stops when you log out, until an admin runs: sudo loginctl enable-linger %s" % user)
                return 0
        elif _sh(["sudo", "-n", "true"]):               # no user session to hold it: a system service as this user
            tmp = os.path.join(os.path.dirname(STATE), "unit.tmp")
            with open(tmp, "w") as f:
                f.write(_unit_text(user=user, wanted="multi-user.target"))
            _stop_strays()
            ok = (_sh(["sudo", "-n", "install", "-m", "644", tmp, system_unit])
                  and _sh(["sudo", "-n", "systemctl", "daemon-reload"])
                  and _sh(["sudo", "-n", "systemctl", "enable", "onecmd-agent"])
                  and _sh(["sudo", "-n", "systemctl", "restart", "onecmd-agent"]))
            os.remove(tmp)
            if ok:
                print("1cmd: the agent runs as a system service, as %s" % user)
                return 0
    # Nothing to hold it: a background process, started again at boot by cron where there is one.
    _stop_strays()
    with open(log_path, "ab") as out:
        subprocess.Popen([sys.executable, me, "run"], stdin=subprocess.DEVNULL, stdout=out, stderr=out,
                         start_new_session=True)
    boot = False
    if shutil.which("crontab"):
        try:
            old = subprocess.run(["crontab", "-l"], stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=20).stdout.decode()
            line = "@reboot %s %s run >%s 2>&1" % (sys.executable, me, log_path)
            boot = subprocess.run(["crontab", "-"], input=(old.rstrip("\n") + "\n" + line + "\n").lstrip("\n").encode(),
                                  timeout=20).returncode == 0
        except (OSError, subprocess.SubprocessError):
            pass
    print("1cmd: no service manager is available to this user here, so the agent runs as a plain\n"
          "background process%s. That works, with two limits: nothing restarts it if it dies, and a job\n"
          "that runs out of memory can take it and the other jobs with it.\n"
          "To fix it, have an admin run `sudo loginctl enable-linger %s` (or run `python3 %s root on`),\n"
          "then: python3 %s service"
          % (" (cron starts it at boot)" if boot else ", and not after a reboot", user, me, me))
    return 0


# ---- Windows ---------------------------------------------------------------------------
#
# The same agent, with what Windows has instead: commands run with PowerShell,
# a scheduled task (and a small supervisor) keeps the agent running, and
# "root" is a task that was registered with administrator rights.

TASK = "1cmd agent"


_pdh = {}


def _win_counters(path):
    """{instance: value} of a wildcard performance counter (a rate is since the previous call), or None."""
    import ctypes
    from ctypes import wintypes

    class Value(ctypes.Structure):
        _fields_ = [("status", wintypes.DWORD), ("value", ctypes.c_double)]

    class Item(ctypes.Structure):
        _fields_ = [("name", ctypes.c_wchar_p), ("v", Value)]
    pdh = ctypes.windll.pdh
    H, D = ctypes.c_void_p, wintypes.DWORD
    for fn, args in (("PdhOpenQueryW", [ctypes.c_wchar_p, ctypes.c_void_p, ctypes.POINTER(H)]),
                     ("PdhAddEnglishCounterW", [H, ctypes.c_wchar_p, ctypes.c_void_p, ctypes.POINTER(H)]),
                     ("PdhCollectQueryData", [H]),
                     ("PdhGetFormattedCounterArrayW", [H, D, ctypes.POINTER(D), ctypes.POINTER(D), ctypes.c_void_p])):
        getattr(pdh, fn).argtypes, getattr(pdh, fn).restype = args, D
    if path not in _pdh:
        q, c = H(), H()
        if pdh.PdhOpenQueryW(None, None, ctypes.byref(q)) or pdh.PdhAddEnglishCounterW(q, path, None, ctypes.byref(c)):
            return None
        _pdh[path] = (q, c)
    q, c = _pdh[path]
    if pdh.PdhCollectQueryData(q):
        return {}                                       # no such instance right now
    size, count = D(0), D(0)
    fmt = 0x200 | 0x8000                                # a double, not capped at 100
    if pdh.PdhGetFormattedCounterArrayW(c, fmt, ctypes.byref(size), ctypes.byref(count), None) != 0x800007D2:
        return {}                                       # a rate has nothing to say on its first reading
    buf = ctypes.create_string_buffer(size.value)
    if pdh.PdhGetFormattedCounterArrayW(c, fmt, ctypes.byref(size), ctypes.byref(count), buf):
        return {}
    out = {}
    items = ctypes.cast(buf, ctypes.POINTER(Item))
    for i in range(count.value):
        if items[i].v.status in (0, 1):                 # valid data, new data
            out[items[i].name] = out.get(items[i].name, 0.0) + items[i].v.value
    return out


def _luid(instance):
    m = re.search(r"luid_0x([0-9a-f]+)_0x([0-9a-f]+)", instance.lower())
    return (int(m.group(1), 16) << 32 | int(m.group(2), 16)) if m else None


def _win_gpu_load(samples):
    """{adapter: percent} from the GPU Engine counter: per engine the sum over processes, per card the busiest engine."""
    engines = {}
    for name, value in (samples or {}).items():
        eng = re.search(r"_(eng_\d+)", name.lower())
        key = (_luid(name), eng.group(1) if eng else "")
        engines[key] = engines.get(key, 0.0) + value
    load = {}
    for (luid, _), value in engines.items():
        load[luid] = max(load.get(luid, 0.0), value)
    return {luid: min(100, int(round(v))) for luid, v in load.items()}


def _win_adapters():
    """What DirectX knows of the display adapters: (luid, vendor, name, dedicated MB); luid 0 is one no longer there."""
    import winreg
    out = []
    with winreg.OpenKey(winreg.HKEY_LOCAL_MACHINE, r"SOFTWARE\Microsoft\DirectX") as top:
        for i in range(winreg.QueryInfoKey(top)[0]):
            try:
                with winreg.OpenKey(top, winreg.EnumKey(top, i)) as k:
                    get = lambda name: winreg.QueryValueEx(k, name)[0]
                    out.append((int(get("AdapterLuid")), int(get("VendorId")), str(get("Description")),
                                int(get("DedicatedVideoMemory")) // 2 ** 20))
            except (OSError, ValueError, TypeError):
                continue
    return sorted(out)


def _amd_windows(usage, adapters=None, counters=None):
    adapters = _win_adapters() if adapters is None else adapters
    counters = counters or _win_counters
    mem = counters(r"\GPU Adapter Memory(*)\Dedicated Usage")
    here = None if mem is None else {_luid(n): v for n, v in mem.items()}
    load = _win_gpu_load(counters(r"\GPU Engine(*)\Utilization Percentage")) if usage else {}
    cards = []
    for luid, vendor, name, total in adapters:
        if vendor != AMD or total < MIN_VRAM_MB or not luid or (here is not None and luid not in here):
            continue
        cards.append({"name": name, "vram_mb": total, "util": load.get(luid),
                      "mem_used_mb": int(here[luid]) // 2 ** 20 if here else None, "temp_c": None})
    return cards


def _win_elevated():
    try:
        import ctypes
        return bool(ctypes.windll.shell32.IsUserAnAdmin())
    except Exception:
        return False


def _win_mem():
    """(total MB, available MB)."""
    import ctypes

    class Status(ctypes.Structure):
        _fields_ = [("length", ctypes.c_ulong), ("load", ctypes.c_ulong)] + \
                   [(n, ctypes.c_ulonglong) for n in ("total", "avail", "page_total", "page_avail",
                                                      "virt_total", "virt_avail", "ext")]
    s = Status()
    s.length = ctypes.sizeof(Status)
    if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(s)):
        return 0, 0
    return s.total // 2**20, s.avail // 2**20


def _win_cpu_times():
    """(idle, total) time of all processors since boot."""
    import ctypes
    idle, kernel, user = ctypes.c_ulonglong(), ctypes.c_ulonglong(), ctypes.c_ulonglong()
    if not ctypes.windll.kernel32.GetSystemTimes(ctypes.byref(idle), ctypes.byref(kernel), ctypes.byref(user)):
        raise OSError("GetSystemTimes failed")
    return idle.value, kernel.value + user.value          # kernel time includes idle time


def _win_env():
    """The environment a new login would get now.

    The agent's own was fixed when it started, so without this a program
    installed since then (PATH changed in the registry) would not be found
    until the agent restarts.
    """
    import winreg
    env = dict(os.environ)
    paths = []
    for root, key in ((winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\Session Manager\Environment"),
                      (winreg.HKEY_CURRENT_USER, "Environment")):
        try:
            with winreg.OpenKey(root, key) as k:
                for i in range(winreg.QueryInfoKey(k)[1]):
                    name, value, kind = winreg.EnumValue(k, i)
                    if kind not in (winreg.REG_SZ, winreg.REG_EXPAND_SZ) or name.upper() == "USERNAME":
                        continue
                    value = winreg.ExpandEnvironmentStrings(str(value))
                    if name.upper() == "PATH":
                        paths.append(value)
                    else:
                        env[name.upper()] = value
        except OSError:
            pass
    if paths:
        env["PATH"] = ";".join(p.strip(";") for p in paths if p.strip(";"))
    return env


def _win_shell(path):
    """(name, program): PowerShell 7 when it is installed, else the Windows PowerShell every Windows has."""
    for name in ("pwsh", "powershell"):
        found = shutil.which(name, path=path)
        if found:
            return name, found
    return "powershell", os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32",
                                      "WindowsPowerShell", "v1.0", "powershell.exe")


# Around a command: output as UTF-8, and the exit code a shell would give (that
# of the last thing that ran), which PowerShell on its own does not report.
PS_HEAD = ("$ProgressPreference = 'SilentlyContinue'\n"
           "try { [Console]::OutputEncoding = New-Object System.Text.UTF8Encoding $false; "
           "$OutputEncoding = [Console]::OutputEncoding } catch {}\n")
PS_TAIL = "\nif (-not $?) { if ($LASTEXITCODE) { exit $LASTEXITCODE }; exit 1 }\nexit 0\n"
_job_seq = 0


def _win_start(cmd):
    """Start *cmd* with PowerShell, from a script file (no quoting to get wrong).  Returns (process, file)."""
    global _job_seq
    env = _win_env()
    with _jobs_lock:
        _job_seq += 1
        seq = _job_seq
    folder = os.path.join(DIR, "jobs")
    os.makedirs(folder, exist_ok=True)
    script = os.path.join(folder, "%d-%d.ps1" % (os.getpid(), seq))
    with open(script, "w", encoding="utf-8-sig", newline="") as f:
        f.write(PS_HEAD + cmd + PS_TAIL)
    argv = [_win_shell(env.get("PATH", ""))[1], "-NoLogo", "-NoProfile", "-NonInteractive",
            "-ExecutionPolicy", "Bypass", "-File", script]
    home = env.get("USERPROFILE") or os.path.expanduser("~")
    # Outside the task's job object when Windows allows it, so that ending the
    # agent does not end what it started; no console window; its own group.
    for breakaway in (0x01000000, 0):
        try:
            return subprocess.Popen(argv, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                                    cwd=home, env=env, creationflags=0x08000000 | 0x00000200 | breakaway), script
        except OSError:
            if not breakaway:
                os.remove(script)
                raise


def _win_sid():
    out = _run(["whoami", "/user", "/fo", "csv", "/nh"]).strip()
    sid = out.rsplit(",", 1)[-1].strip().strip('"')
    return sid if sid.startswith("S-1-") else ""


def _win_sleeps():
    """True when Windows puts this machine to sleep after a while on mains power."""
    import re
    out = _run(["powercfg", "/query", "SCHEME_CURRENT", "SUB_SLEEP", "STANDBYIDLE"])
    found = re.findall(r"0x[0-9a-fA-F]{8}", out)       # ... the last two: on mains, on battery
    return len(found) >= 2 and int(found[-2], 16) != 0


def _win_task_xml(sid, boot, command, arguments):
    from xml.sax.saxutils import escape
    trigger = ("<BootTrigger><Enabled>true</Enabled></BootTrigger>" if boot else
               "<LogonTrigger><Enabled>true</Enabled><UserId>%s</UserId></LogonTrigger>" % sid)
    logon, level = ("S4U", "HighestAvailable") if boot else ("InteractiveToken", "LeastPrivilege")
    return ('<?xml version="1.0" encoding="UTF-16"?>\n'
            '<Task version="1.2" xmlns="http://schemas.microsoft.com/windows/2004/02/mit/task">\n'
            '<RegistrationInfo><Description>1cmd machine agent: reports to the hub and runs what it sends'
            '</Description></RegistrationInfo>\n'
            '<Triggers>%s</Triggers>\n'
            '<Principals><Principal id="Author"><UserId>%s</UserId><LogonType>%s</LogonType>'
            '<RunLevel>%s</RunLevel></Principal></Principals>\n'
            '<Settings><MultipleInstancesPolicy>IgnoreNew</MultipleInstancesPolicy>'
            '<DisallowStartIfOnBatteries>false</DisallowStartIfOnBatteries>'
            '<StopIfGoingOnBatteries>false</StopIfGoingOnBatteries>'
            '<StartWhenAvailable>true</StartWhenAvailable><AllowStartOnDemand>true</AllowStartOnDemand>'
            '<Enabled>true</Enabled><ExecutionTimeLimit>PT0S</ExecutionTimeLimit>'
            # 4 is normal priority; a task's default (7) would run every job at low CPU and disk priority.
            '<Priority>4</Priority>'
            '<RestartOnFailure><Interval>PT1M</Interval><Count>999</Count></RestartOnFailure></Settings>\n'
            '<Actions Context="Author"><Exec><Command>%s</Command><Arguments>%s</Arguments></Exec></Actions>\n'
            '</Task>\n' % (trigger, sid, logon, level, escape(command), escape(arguments)))


def _win_pythonw():
    """python without a console window, for what runs in the background."""
    pyw = os.path.join(os.path.dirname(sys.executable), "pythonw.exe")
    return pyw if os.path.exists(pyw) else sys.executable


def _win_supervisor(base):
    try:
        with open(os.path.join(base, "supervisor.json")) as f:
            got = json.load(f)
        return got if isinstance(got, dict) else {}
    except (OSError, ValueError):
        return {}


def _win_stop_old(base):
    """End an agent started earlier.  Not the jobs it started: those run on."""
    old = _win_supervisor(base)
    for key in ("supervisor", "agent"):
        if isinstance(old.get(key), int) and old[key] != os.getpid():
            _sh(["taskkill", "/F", "/PID", str(old[key])])


def _win_started(base, since, wait=25):
    end = time.time() + wait
    while time.time() < end:
        if _win_supervisor(base).get("at", 0) >= since:
            return True
        time.sleep(0.5)
    return False


def _win_register(base, sid, boot):
    """Register the task that keeps the agent running, start it, and see that it did start."""
    xml = os.path.join(base, "task.xml")
    how = "boot" if boot else "logon"
    with open(xml, "w", encoding="utf-16") as f:
        f.write(_win_task_xml(sid, boot, _win_pythonw(), '"%s" supervise %s' % (os.path.join(base, "agent.py"), how)))
    try:
        if not sid or not _sh(["schtasks", "/Create", "/TN", TASK, "/XML", xml, "/F"]):
            return False
    finally:
        os.remove(xml)
    since = time.time()
    _win_stop_old(base)
    _sh(["schtasks", "/Run", "/TN", TASK])
    if _win_started(base, since):
        return True
    _sh(["schtasks", "/Delete", "/TN", TASK, "/F"])
    return False


def _win_run_key(value):
    """Start at login without Task Scheduler: the user's Run key (None removes it)."""
    import winreg
    try:
        with winreg.OpenKey(winreg.HKEY_CURRENT_USER, r"Software\Microsoft\Windows\CurrentVersion\Run", 0,
                            winreg.KEY_SET_VALUE) as k:
            if value:
                winreg.SetValueEx(k, TASK, 0, winreg.REG_SZ, value)
            else:
                winreg.DeleteValue(k, TASK)
        return True
    except OSError:
        return False


def _win_service_admin(sid, result):
    """The part of `service` that needs administrator rights; started by it, elevated."""
    ok = _win_register(os.path.dirname(_self_path()), sid, boot=True)
    with open(result, "w") as f:
        f.write("ok" if ok else "failed")
    return 0 if ok else 1


def _win_service():
    base, me = os.path.dirname(_self_path()), _self_path()
    sid = _win_sid()
    boot_note = ("1cmd: the agent runs as a scheduled task with administrator rights. It starts with Windows,\n"
                 "before anyone logs in, and the hub can do admin work here.")
    if _win_elevated():
        if _win_register(base, sid, boot=True):
            _win_run_key(None)
            print(boot_note)
            return 0
    elif sid and os.environ.get("ONECMD_NO_ROOT") != "1" and sys.stdin is not None and sys.stdin.isatty():
        print("1cmd: Windows now asks once for administrator rights. With them the agent starts with the\n"
              "machine and the hub can do admin work here (install software, set up ssh). No skips it.")
        sys.stdout.flush()
        result = os.path.join(base, "service.result")
        try:
            os.remove(result)
        except OSError:
            pass
        q = lambda text: text.replace("'", "''")
        ps = ("try { Start-Process -FilePath '%s' -ArgumentList '%s' -Verb RunAs -Wait -WindowStyle Hidden } "
              "catch { exit 1 }" % (q(sys.executable), q('"%s" service-admin %s "%s"' % (me, sid, result))))
        _sh([_win_shell(os.environ.get("PATH", ""))[1], "-NoProfile", "-Command", ps], timeout=600)
        try:
            with open(result) as f:
                ok = f.read().strip() == "ok"
            os.remove(result)
        except OSError:
            ok = False
        if ok:
            _win_run_key(None)
            print(boot_note)
            return 0
    # Without administrator rights: for this user, from their login on.
    if _win_register(base, sid, boot=False):
        _win_run_key(None)
    else:
        _win_stop_old(base)
        since = time.time()
        argv = [_win_pythonw(), me, "supervise", "logon"]
        subprocess.Popen(argv, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                         close_fds=True, creationflags=0x00000008 | 0x00000200)
        if not (_win_run_key(subprocess.list2cmdline(argv)) and _win_started(base, since)):
            print("1cmd: could not set the agent up to start by itself; it runs until this login ends")
            return 1
    print("1cmd: the agent runs without administrator rights. It starts when %s logs in to Windows, not\n"
          "before, and the hub cannot do admin work here (install software, set up ssh).\n"
          "To change that, in a PowerShell window, saying Yes to the prompt:\n"
          "  & '%s' '%s' service" % (_login_env().get("USER", "this user"), sys.executable, me))
    return 0


def cmd_supervise(how):
    """Windows: keep the agent running.  This is what the scheduled task starts.

    Windows cannot replace a running program in place, so an agent that has
    updated itself ends with UPDATED and is started again from here, as it is
    after a crash.  Ends for good when the hub has forgotten this machine.
    """
    import msvcrt
    base = os.path.dirname(_self_path())
    lock = open(os.path.join(base, "supervisor.lock"), "a")
    try:
        msvcrt.locking(lock.fileno(), msvcrt.LK_NBLCK, 1)       # one supervisor per agent
    except OSError:
        return 0
    env = dict(os.environ, ONECMD_SERVICE=how)
    while True:
        with open(os.path.join(base, "agent.log"), "ab") as log:
            proc = subprocess.Popen([sys.executable, _self_path(), "run"], stdin=subprocess.DEVNULL,
                                    stdout=log, stderr=log, env=env, **_NOWIN)
        tmp = os.path.join(base, "supervisor.json.tmp")
        with open(tmp, "w") as f:
            json.dump({"supervisor": os.getpid(), "agent": proc.pid, "how": how, "at": time.time()}, f)
        os.replace(tmp, os.path.join(base, "supervisor.json"))
        code = proc.wait()
        if code == 0 or not os.path.exists(STATE):
            return 0
        time.sleep(1 if code == UPDATED else 10)


_risks_seen = None


def _risks():
    """Things about how this agent runs that can cost the owner work, as short codes.

    "no-service": nothing supervises the agent (see cmd_service).
    "no-linger": a user service whose user is not lingering ends at logout.
    "no-task", "login-only", "sleeps": the same questions on Windows (nothing
    starts the agent; it starts at login only; the machine goes to sleep).
    "oomd:<unit>": systemd-oomd is told to kill whole groups at <unit>, above
    this agent; under memory pressure, also from page cache, it ends a tmux
    and everything in it at once, instead of the one process that grew.
    Looked at once an hour.
    """
    global _risks_seen
    if _risks_seen and time.time() - _risks_seen[1] < 3600:
        return _risks_seen[0]
    out = []
    if WIN:
        how = os.environ.get("ONECMD_SERVICE", "")
        out = (["no-task"] if not how else [] if how == "boot" else ["login-only"]) + (["sleeps"] if _win_sleeps() else [])
        _risks_seen = (out, time.time())
        return out
    if not os.environ.get("INVOCATION_ID") and os.environ.get("XPC_SERVICE_NAME") != LAUNCHD:
        out.append("no-service")
    try:
        with open("/proc/self/cgroup") as f:
            path = f.read().strip().splitlines()[-1].split(":", 2)[2]
    except (OSError, IndexError):
        path = ""
    if os.getuid() != 0 and "/user@" in path and \
            "Linger=no" in _run(["loginctl", "show-user", _login_env().get("USER", ""), "-p", "Linger"]):
        out.append("no-linger")
    scope = []                                    # units above the user manager are the system's
    for unit in [p for p in path.split("/") if p.endswith((".slice", ".service", ".scope"))]:
        got = _run(["systemctl"] + scope + ["show", unit, "-p", "ManagedOOMMemoryPressure", "-p", "ManagedOOMSwap"])
        if "=kill" in got:
            out.append("oomd:" + unit)
        if unit.startswith("user@"):
            scope = ["--user"]
    _risks_seen = (out, time.time())
    return out


_scope = None


def _scope_prefix():
    """How to start a job in a systemd scope of its own, or [] where that does not work.

    In its own scope a job is outside the agent's service: it outlives a stop
    or restart of the agent, and a process of it running out of memory costs
    that process only (OOMPolicy=continue), not the tmux or the agent beside it.
    """
    global _scope
    if _scope is None:
        _scope = []
        if shutil.which("systemd-run"):
            base = ["systemd-run", "--scope", "--quiet"] + ([] if os.getuid() == 0 else ["--user"])
            for extra in (["--collect", "-p", "OOMPolicy=continue"], ["--collect"], []):
                try:
                    if subprocess.run(base + extra + ["true"], stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                      stderr=subprocess.DEVNULL, timeout=15).returncode == 0:
                        _scope = base + extra
                        break
                except (OSError, subprocess.SubprocessError):
                    break
    return _scope


def run_command(cmd, timeout):
    """Run *cmd* with the shell.  Returns (exit code, combined output tail, seconds)."""
    if os.path.exists(NO_EXEC):
        return 126, "remote commands are turned off on this machine (agent.py exec on)", 0.0
    start = time.time()
    script = None
    try:
        if WIN:
            proc, script = _win_start(cmd)
        else:
            env = _login_env()
            env["PATH"] = env.get("PATH", "") + ":/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin"
            proc = subprocess.Popen(_scope_prefix() + ["/bin/sh", "-c", cmd], stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL, cwd=env["HOME"], env=env,
                                    start_new_session=True)
    except OSError as e:
        return 127, "cannot start: %s" % e, 0.0
    try:
        out, _ = proc.communicate(timeout=timeout)
        code, note = proc.returncode, ""
    except subprocess.TimeoutExpired:
        try:
            if WIN:
                _sh(["taskkill", "/T", "/F", "/PID", str(proc.pid)])    # the whole tree, not just the shell
            else:
                os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            proc.kill()
        try:
            out, _ = proc.communicate(timeout=20)
        except subprocess.TimeoutExpired:     # something it started still holds the pipe
            out = b""
        code, note = 124, "\n[stopped after %ds]" % timeout
    if script:
        try:
            os.remove(script)
        except OSError:
            pass
    text = (out or b"").decode("utf-8", "replace")
    if WIN:                                   # PowerShell 7 colours its errors even into a pipe
        import re
        text = re.sub(r"\x1b\[[0-9;]*m", "", text)
    if len(text) > MAX_OUTPUT:
        text = "[... earlier output cut ...]\n" + text[-MAX_OUTPUT:]
    return code, text + note, round(time.time() - start, 2)


def _do_job(st, auth, job):
    global _jobs_running
    try:
        code, out, secs = run_command(str(job.get("cmd", "")), int(job.get("timeout", 60)))
        for _ in range(3):
            try:
                _post(st["hub"] + "/api/result", {"id": job.get("id"), "exit": code,
                                                  "output": out, "seconds": secs}, auth=auth)
                break
            except (urllib.error.URLError, OSError, ValueError):
                time.sleep(3)
    finally:
        with _jobs_lock:
            _jobs_running -= 1


def _hub_conn(hub, timeout):
    u = urllib.parse.urlsplit(hub)
    if u.scheme == "https":
        import ssl
        return http.client.HTTPSConnection(u.hostname, u.port or 443, timeout=timeout,
                                           context=ssl.create_default_context())
    return http.client.HTTPConnection(u.hostname, u.port or 80, timeout=timeout)


def _tunnel(st, auth, req):
    """Bridge a local port to the hub for one connection (e.g. ssh to 127.0.0.1:22)."""
    global _tunnels_open
    tid, port = req.get("id"), int(req.get("port", 22))
    base = urllib.parse.urlsplit(st["hub"]).path.rstrip("/")
    try:
        sock = socket.create_connection(("127.0.0.1", port), timeout=10)
    except OSError:
        return
    down = _hub_conn(st["hub"], 3600)
    up = _hub_conn(st["hub"], 3600)
    closed = threading.Event()

    def shut():
        closed.set()
        for c in (sock,):
            try:
                c.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    def to_sock():
        # GET /down: hub -> machine bytes, written to the local port.
        try:
            down.request("GET", base + "/api/tunnel/%s/down" % tid, headers={"Authorization": "Bearer " + auth})
            resp = down.getresponse()
            if resp.status != 200:
                shut()
                return
            while not closed.is_set():
                chunk = resp.read1(65536)
                if not chunk:
                    # The far end finished sending: pass the half-close on and
                    # keep the other direction open until the port is done.
                    try:
                        sock.shutdown(socket.SHUT_WR)
                    except OSError:
                        shut()
                    return
                sock.sendall(chunk)
        except (OSError, http.client.HTTPException):
            shut()

    def to_hub():
        # POST /up (chunked): machine -> hub bytes, read from the local port.
        try:
            up.putrequest("POST", base + "/api/tunnel/%s/up" % tid, skip_accept_encoding=True)
            up.putheader("Authorization", "Bearer " + auth)
            up.putheader("Transfer-Encoding", "chunked")
            up.endheaders()
            while not closed.is_set():
                data = sock.recv(65536)
                if not data:
                    break
                up.send(b"%x\r\n%s\r\n" % (len(data), data))
            up.send(b"0\r\n\r\n")
            up.getresponse().read()
        except (OSError, http.client.HTTPException):
            return
        finally:
            shut()

    with _jobs_lock:
        _tunnels_open += 1
    try:
        t = threading.Thread(target=to_sock, daemon=True)
        t.start()
        to_hub()
        t.join(5)
    finally:
        for c in (down, up, sock):
            try:
                c.close()
            except OSError:
                pass
        with _jobs_lock:
            _tunnels_open -= 1


def _job_loop(st, auth):
    """Hold a long poll open to the hub and run what it hands back."""
    global _jobs_running
    backoff = 2
    while True:
        try:
            with _jobs_lock:
                busy = _jobs_running >= MAX_PARALLEL
            if busy:
                time.sleep(1)
                continue
            resp = _post(st["hub"] + "/api/poll", {}, auth=auth, timeout=50)
            backoff = 2
            job = resp.get("job")
            if job:
                with _jobs_lock:
                    _jobs_running += 1
                threading.Thread(target=_do_job, args=(st, auth, job), daemon=True).start()
            tun = resp.get("tunnel")
            if tun:
                threading.Thread(target=_tunnel, args=(st, auth, tun), daemon=True).start()
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                return
            time.sleep(60 if e.code == 404 else backoff)
            backoff = min(backoff * 2, 60)
        except Exception:
            time.sleep(backoff)
            backoff = min(backoff * 2, 60)


ROUTES = os.path.join(os.path.dirname(STATE), "routes.json")


def _pinned_keys(name):
    """Host keys of *name* that `1cmd link` wrote here (read on that machine itself)."""
    keys = set()
    try:
        with open(os.path.join(_login_env()["HOME"], ".ssh", "known_hosts_1cmd")) as f:
            for line in f:
                parts = line.split()
                if len(parts) >= 3 and parts[0] == "1cmd-" + name:
                    keys.add(parts[2])
    except OSError:
        pass
    return keys


def _direct_route(name, port, addrs):
    """The first of *addrs* that is really *name*: it answers with a pinned host key.

    An address alone proves nothing (192.168.1.5 is a different machine on
    another network), so one that answers with any other key is passed over
    and the hub relays instead.  The answer is remembered for ten minutes
    (one minute when nothing answered).
    """
    keys = _pinned_keys(name)
    if not addrs or not keys or not shutil.which("ssh-keyscan"):
        return None
    tag = "%s:%d" % (name, port)
    try:
        with open(ROUTES) as f:
            routes = json.load(f)
    except (OSError, ValueError):
        routes = {}
    addr, at = (routes.get(tag) or ["", 0])[:2]
    age = time.time() - at
    if addr in addrs and 0 <= age < 600:
        return addr
    if addr == "" and 0 <= age < 60:
        return None
    found = ""
    for addr in addrs[:6]:
        try:
            socket.create_connection((addr, port), timeout=1).close()
        except OSError:
            continue
        seen = _run(["ssh-keyscan", "-T", "3", "-p", str(port), addr], timeout=10)
        if any(len(l.split()) >= 3 and l.split()[2] in keys for l in seen.splitlines()):
            found = addr
            break
    routes[tag] = [found, time.time()]
    try:
        tmp = ROUTES + ".%d" % os.getpid()
        with open(tmp, "w") as f:
            json.dump(routes, f)
        os.replace(tmp, ROUTES)
    except OSError:
        pass
    return found or None


def _binary_stdio():
    if WIN:                                   # no newline translation on the byte stream
        import msvcrt
        for fd in (0, 1):
            msvcrt.setmode(fd, os.O_BINARY)


def _bridge(sock):
    """stdio <-> a socket, until both directions have ended."""
    _binary_stdio()
    def to_stdout():
        try:
            while True:
                chunk = sock.recv(65536)
                if not chunk:
                    return
                os.write(1, chunk)
        except OSError:
            return
        finally:
            os._exit(0)

    reader = threading.Thread(target=to_stdout, daemon=True)
    reader.start()
    try:
        while True:
            data = os.read(0, 65536)
            if not data:
                break
            sock.sendall(data)
        sock.shutdown(socket.SHUT_WR)
    except OSError:
        pass
    reader.join()
    return 0


def cmd_connect(name, port=22, addrs=(), probe=False):
    """Bridge stdio to <port> on another machine (ssh ProxyCommand): directly when
    one of *addrs* is that machine, otherwise through the hub."""
    addr = _direct_route(name, port, list(addrs))
    if probe:
        print("direct %s" % addr if addr else "relay")
        return 0
    if addr:
        try:
            sock = socket.create_connection((addr, port), timeout=5)
            sock.settimeout(None)
            return _bridge(sock)
        except OSError:
            try:
                os.remove(ROUTES)             # moved networks: look again next time
            except OSError:
                pass
    try:
        st = _load()
    except (OSError, ValueError):
        sys.stderr.write("1cmd: this machine has not joined a hub\n")
        return 1
    auth = "%s.%s" % (st["id"], st["secret"])
    base = urllib.parse.urlsplit(st["hub"]).path.rstrip("/")
    try:
        resp = _post(st["hub"] + "/api/tunnel/peer/open", {"machine": name, "port": int(port)},
                     auth=auth, timeout=40)
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = json.loads(e.read().decode()).get("detail", "")
        except Exception:
            pass
        sys.stderr.write("1cmd: %s\n" % (detail or e.reason))
        return 1
    except (urllib.error.URLError, OSError, ValueError) as e:
        sys.stderr.write("1cmd: cannot reach the hub: %s\n" % e)
        return 1
    pid = resp.get("id", "")
    _binary_stdio()
    down, up = _hub_conn(st["hub"], 3600), _hub_conn(st["hub"], 3600)
    stdin, stdout = sys.stdin.buffer, sys.stdout.buffer

    def to_stdout():
        try:
            down.request("GET", base + "/api/tunnel/peer/%s/down" % pid, headers={"Authorization": "Bearer " + auth})
            r = down.getresponse()
            if r.status != 200:
                return
            while True:
                chunk = r.read1(65536)
                if not chunk:
                    return
                stdout.write(chunk)
                stdout.flush()
        except (OSError, http.client.HTTPException):
            return
        finally:
            os._exit(0)                       # the far end closed: end the ProxyCommand

    reader = threading.Thread(target=to_stdout, daemon=True)
    reader.start()
    try:
        up.putrequest("POST", base + "/api/tunnel/peer/%s/up" % pid, skip_accept_encoding=True)
        up.putheader("Authorization", "Bearer " + auth)
        up.putheader("Transfer-Encoding", "chunked")
        up.endheaders()
        while True:
            data = os.read(stdin.fileno(), 65536)
            if not data:
                break
            up.send(b"%x\r\n%s\r\n" % (len(data), data))
        up.send(b"0\r\n\r\n")
        up.getresponse().read()
    except (OSError, http.client.HTTPException):
        pass
    reader.join()               # the rest of the answer; it ends the process when done
    return 0


def cmd_join(hub, token):
    hub = hub.rstrip("/")
    try:
        body = {"token": token, "inventory": inventory()}
        try:        # joining again from the same machine keeps its entry on the hub
            old = _load()
            if old.get("hub") == hub and old.get("id") and old.get("secret"):
                body["previous"] = "%s.%s" % (old["id"], old["secret"])
        except (OSError, ValueError, AttributeError):
            pass
        resp = _post(hub + "/api/join", body)
    except urllib.error.HTTPError as e:
        detail = ""
        try:
            detail = json.loads(e.read().decode()).get("detail", "")
        except Exception:
            pass
        print("join refused: %s" % (detail or e.reason), file=sys.stderr)
        return 1
    except (urllib.error.URLError, OSError) as e:
        print("cannot reach the hub at %s: %s" % (hub, e), file=sys.stderr)
        return 1
    _save({"hub": hub, "id": resp["id"], "secret": resp["secret"], "name": resp["name"]})
    if resp.get("pending"):
        print("asked to join as %s; waiting for the hub owner to approve" % resp["name"])
    else:
        print("joined as %s" % resp["name"]
              + (" (this machine was already known to the hub; it keeps its entry)" if resp.get("rejoined") else ""))
    return 0


def cmd_run(once=False):
    try:
        st = _load()
    except (OSError, ValueError):
        print("not joined yet (no %s)" % STATE, file=sys.stderr)
        return 1
    auth = "%s.%s" % (st["id"], st["secret"])
    interval, backoff = 30, 5
    last_inv, last_inv_at = None, 0.0
    if not once:
        if not WIN:
            _protect_unit()
        threading.Thread(target=_job_loop, args=(st, auth), daemon=True).start()
    while True:
        usage = metrics()
        usage["agent_sha"] = _self_sha()[:12]
        body = {"agent": VERSION, "metrics": usage}
        inv = inventory()
        if inv != last_inv or time.time() - last_inv_at > INVENTORY_EVERY:
            body["inventory"] = inv
        try:
            resp = _post(st["hub"] + "/api/heartbeat", body, auth=auth)
            if "inventory" in body:
                last_inv, last_inv_at = inv, time.time()
            interval = max(5, min(int(resp.get("interval", 30)), 600))
            backoff = 5
            wait = interval
            if not once and _jobs_running == 0 and _tunnels_open == 0:  # not while busy
                _maybe_update(st["hub"], resp.get("agent_sha256"))
        except urllib.error.HTTPError as e:
            if e.code in (401, 403):
                # Forgotten by the hub: stop for good (exit 0 so the service
                # manager does not restart us).
                print("the hub no longer knows this machine; stopping", file=sys.stderr)
                return 0
            wait, backoff = backoff, min(backoff * 2, 300)
        except (urllib.error.URLError, OSError, ValueError):
            wait, backoff = backoff, min(backoff * 2, 300)
        if once:
            return 0 if backoff == 5 else 1
        time.sleep(wait)


def main(argv):
    _wsl_path()
    if len(argv) == 4 and argv[1] == "join":
        return cmd_join(argv[2], argv[3])
    if len(argv) >= 3 and argv[1] == "connect":
        rest, addrs = argv[3:], []
        if "--try" in rest[:-1]:
            addrs = [a for a in rest[rest.index("--try") + 1].split(",") if a]
        port = int(rest[0]) if rest and rest[0].isdigit() else 22
        return cmd_connect(argv[2], port, addrs, probe="--probe" in rest)
    if len(argv) == 2 and argv[1] == "service":
        return cmd_service()
    if WIN and len(argv) == 3 and argv[1] == "supervise":
        return cmd_supervise(argv[2])
    if WIN and len(argv) == 4 and argv[1] == "service-admin":
        return _win_service_admin(argv[2], argv[3])
    if len(argv) == 3 and argv[1] == "root" and argv[2] in ("on", "off"):
        return cmd_root(argv[2])
    if len(argv) >= 2 and argv[1] == "run":
        return cmd_run(once="--once" in argv[2:])
    if len(argv) == 2 and argv[1] == "inventory":
        print(json.dumps(inventory(), indent=2))
        return 0
    if len(argv) == 3 and argv[1] == "exec" and argv[2] in ("on", "off"):
        if argv[2] == "off":
            os.makedirs(os.path.dirname(NO_EXEC), mode=0o700, exist_ok=True)
            open(NO_EXEC, "w").close()
        elif os.path.exists(NO_EXEC):
            os.remove(NO_EXEC)
        print("remote commands: %s" % argv[2])
        return 0
    if len(argv) == 2 and argv[1] == "metrics":
        _cpu_percent()
        time.sleep(0.5)
        print(json.dumps(metrics(), indent=2))
        return 0
    print(__doc__.strip(), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
