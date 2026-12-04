#!/usr/bin/env python3
"""1cmd machine agent.  Single file, standard library only (Python 3.8+).

  agent.py join <hub_url> <token>    enrol this machine with a one-time token
  agent.py run [--once]              report to the hub (heartbeat + inventory)
  agent.py inventory                 print what would be reported

Only outbound HTTPS to the hub; nothing listens on this machine.
State: ~/.1cmd/agent.json (mode 600) holds the hub URL and this machine's secret.
"""
import glob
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

VERSION = "0.1"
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
        body = {"agent": VERSION}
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
    print(__doc__.strip(), file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv))
