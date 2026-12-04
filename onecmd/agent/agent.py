#!/usr/bin/env python3
"""1cmd machine agent.  Single file, standard library only (Python 3.8+).

  agent.py join <hub_url> <token>    enrol this machine with a one-time token
  agent.py run [--once]              report to the hub (heartbeat + inventory)
  agent.py inventory                 print what would be reported
  agent.py metrics                   print current usage as reported

While running, the agent replaces itself with the hub's current agent.py when
the hub announces a different one (checked by SHA-256 before it is installed).

Only outbound HTTPS to the hub; nothing listens on this machine.
State: ~/.1cmd/agent.json (mode 600) holds the hub URL and this machine's secret.
"""
import glob
import hashlib
import json
import os
import platform
import shutil
import socket
import subprocess
import sys
import time
import urllib.error
import urllib.request

VERSION = "0.3"
STATE = os.path.join(os.path.expanduser("~"), ".1cmd", "agent.json")
INVENTORY_EVERY = 3600      # resend inventory at least this often (seconds)


def _run(cmd, timeout=10):
    try:
        p = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                           timeout=timeout, universal_newlines=True)
        return p.stdout if p.returncode == 0 else ""
    except (OSError, subprocess.SubprocessError):
        return ""


def _mem_mb():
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
    try:
        with open("/etc/os-release") as f:
            for line in f:
                if line.startswith("PRETTY_NAME="):
                    return line.split("=", 1)[1].strip().strip('"')
    except OSError:
        pass
    return "%s %s" % (platform.system(), platform.release())


def _gpus():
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
        "user": os.environ.get("USER") or os.environ.get("LOGNAME") or "",
        "agent": VERSION,
    }


_prev_cpu = None


def _cpu_percent():
    """CPU busy % since the previous call (Linux); load average otherwise."""
    global _prev_cpu
    try:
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
        trial = subprocess.run([sys.executable, tmp, "run", "--once"], timeout=180,
                               stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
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


def cmd_join(hub, token):
    hub = hub.rstrip("/")
    try:
        resp = _post(hub + "/api/join", {"token": token, "inventory": inventory()})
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
        print("joined as %s" % resp["name"])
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
            if not once:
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
    if len(argv) == 4 and argv[1] == "join":
        return cmd_join(argv[2], argv[3])
    if len(argv) >= 2 and argv[1] == "run":
        return cmd_run(once="--once" in argv[2:])
    if len(argv) == 2 and argv[1] == "inventory":
        print(json.dumps(inventory(), indent=2))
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
