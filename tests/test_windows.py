"""Native Windows: the agent, the join line and ssh, on a real Windows machine.

Everything here is skipped elsewhere.  The end-to-end test changes the machine
it runs on (a scheduled task, files in the real profile, Windows' ssh server),
so it runs only where ONECMD_WINDOWS_E2E=1 says that is wanted: CI.
"""
from __future__ import annotations

import asyncio
import importlib.util
import json
import os
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.skipif(sys.platform != "win32", reason="Windows only")

AGENT_FILE = Path(__file__).parent.parent / "onecmd" / "agent" / "agent.py"
POWERSHELL = os.path.join(os.environ.get("SystemRoot", r"C:\Windows"), "System32", "WindowsPowerShell", "v1.0",
                          "powershell.exe")


def _agent(name="agent_win_test"):
    spec = importlib.util.spec_from_file_location(name, AGENT_FILE)
    agent = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(agent)
    return agent


def _wait(cond, timeout=30.0):
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(0.25)
    return False


def test_inventory_and_metrics():
    agent = _agent()
    inv = agent.inventory()
    assert inv["os"].startswith("Windows") and inv["mem_mb"] > 512 and inv["cpus"] >= 1
    assert inv["shell"] in ("pwsh", "powershell") and inv["user"]
    assert len(inv["machine_uid"]) == 32
    assert inv["root"] in ("admin", "")
    agent._cpu_percent()
    time.sleep(0.5)
    m = agent.metrics()
    assert 0 <= m["cpu"] <= 100 and 0 < m["mem_used_mb"] < m["mem_total_mb"]
    assert agent._win_sid().startswith("S-1-5-")
    assert isinstance(agent._win_sleeps(), bool)
    env = agent._win_env()
    assert "system32" in env["PATH"].lower() and env.get("USERNAME") != "SYSTEM"


def test_performance_counters_and_display_adapters():
    """What the agent reads AMD cards with works on this Windows, with or without such a card."""
    agent = _agent("agent_counters")
    cpu = r"\Processor(*)\% Processor Time"
    assert isinstance(agent._win_counters(cpu), dict)          # a rate: it may have nothing on its first reading
    time.sleep(1)
    again = agent._win_counters(cpu)
    assert "_Total" in again and 0 <= again["_Total"] <= 100, again
    assert agent._win_counters(r"\No Such Object(*)\Nothing") is None
    adapters = agent._win_adapters()
    print("adapters:", adapters, "amd:", agent._amd(usage=True))
    assert isinstance(adapters, list) and all(len(a) == 4 for a in adapters)
    assert [g["index"] for g in agent._gpu_metrics()] == list(range(len(agent._gpus())))


@pytest.mark.parametrize("shell", ["powershell", "pwsh"])
def test_commands_in_both_powershells(shell, monkeypatch):
    """Exit codes, output and timeouts mean the same in Windows PowerShell 5.1 and PowerShell 7."""
    import shutil
    program = POWERSHELL if shell == "powershell" else shutil.which("pwsh")
    if not program:
        pytest.skip("PowerShell 7 is not installed here")
    agent = _agent("agent_win_" + shell)
    monkeypatch.setattr(agent, "_win_shell", lambda path: (shell, program))

    def run(cmd, timeout=60):
        code, out, _ = agent.run_command(cmd, timeout)
        return code, out.strip()

    assert run("Write-Output ('a' + 'b')") == (0, "ab")
    assert run("cmd /c exit 7")[0] == 7                        # a program's exit code
    assert run("cmd /c exit 7; Write-Output fine") == (0, "fine")     # the last command decides, as in sh
    assert run("exit 3")[0] == 3
    code, out = run("Get-Item C:\\no-such-thing-1cmd")
    assert code == 1 and "no-such-thing-1cmd" in out          # errors are in the output
    assert "\x1b" not in out                                  # without PowerShell 7's colour codes
    assert run("throw 'stop here'")[0] == 1
    assert run("Write-Output 'h\u00e9llo \u4f60\u597d'") == (0, "h\u00e9llo \u4f60\u597d")
    assert run("python -c \"print('from a program')\"; $x = 5; Write-Output $x")[1].endswith("5")
    assert run("(Get-Location).Path")[1].lower() == os.path.expanduser("~").lower()
    assert run("if ($true) {\n  Write-Output 'several'\n}\nWrite-Output 'lines'") == (0, "several\r\nlines")
    start = time.time()
    code, out = run("Start-Process -NoNewWindow -Wait cmd -ArgumentList '/c','ping -n 60 127.0.0.1'", timeout=3)
    assert code == 124 and "stopped after 3s" in out and time.time() - start < 40
    assert not list((Path(agent.DIR) / "jobs").glob("*.ps1"))            # script files are removed


def test_task_definition_is_valid_xml():
    import xml.etree.ElementTree as ET
    agent = _agent()
    for boot in (True, False):
        root = ET.fromstring(agent._win_task_xml("S-1-5-21-1-2-3-1001", boot, r"C:\a b\pythonw.exe",
                                                 '"C:\\a & b\\agent.py" supervise boot').split("?>", 1)[1])
        ns = {"t": "http://schemas.microsoft.com/windows/2004/02/mit/task"}
        assert root.find(".//t:Command", ns).text == r"C:\a b\pythonw.exe"
        assert root.find(".//t:LogonType", ns).text == ("S4U" if boot else "InteractiveToken")
        assert root.find(".//t:Priority", ns).text == "4"


# ---- end to end -----------------------------------------------------------------------

PROXY = r'''
import os, socket, sys, threading, msvcrt
for fd in (0, 1):
    msvcrt.setmode(fd, os.O_BINARY)
s = socket.create_connection(("127.0.0.1", int(sys.argv[1])))
s.sendall(("%s 22\n" % sys.argv[2]).encode())
def down():
    while True:
        d = s.recv(65536)
        if not d:
            os._exit(0)
        os.write(1, d)
threading.Thread(target=down, daemon=True).start()
while True:
    d = os.read(0, 65536)
    if not d:
        break
    s.sendall(d)
s.shutdown(socket.SHUT_WR)
threading.Event().wait(30)
'''


@pytest.mark.skipif(os.environ.get("ONECMD_WINDOWS_E2E") != "1", reason="changes this machine; set ONECMD_WINDOWS_E2E=1")
def test_join_run_restart_update_ssh(tmp_path):
    import uvicorn

    from onecmd.hub import fleetkey
    from onecmd.hub.cli import remote_command
    from onecmd.hub.jobs import Broker
    from onecmd.hub.machines import Registry
    from onecmd.hub.tunnel import Tunnels
    from onecmd.hub.web import create_app

    def free_port():
        with socket.socket() as s:
            s.bind(("127.0.0.1", 0))
            return s.getsockname()[1]
    port, pport = free_port(), free_port()
    url = f"http://127.0.0.1:{port}"
    reg, broker = Registry(str(tmp_path / "m.sqlite")), Broker()
    server = uvicorn.Server(uvicorn.Config(
        create_app(reg, url, broker=broker, poll_hold=2.0, tunnels=Tunnels(broker), proxy_host="127.0.0.1",
                   proxy_port=pport), host="127.0.0.1", port=port, log_level="error"))
    threading.Thread(target=lambda: asyncio.run(server.serve()), daemon=True).start()
    assert _wait(lambda: server.started)

    # The real profile, not the test sandbox: the scheduled task runs outside this process.
    home = os.environ["HOMEDRIVE"] + os.environ["HOMEPATH"]
    env = dict(os.environ, USERPROFILE=home, HOME=home)
    env.pop("PSModulePath", None)          # as in a PowerShell window, not one started from PowerShell 7
    base = Path(home) / ".1cmd"

    def show(title, text):
        print(f"\n---- {title} ----\n{text}", flush=True)

    # 1. The join line, as the owner pastes it into PowerShell.
    line = f"irm {url}/j/{reg.new_token()} | iex"
    r = subprocess.run([POWERSHELL, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", line], env=env,
                       capture_output=True, text=True, timeout=600)
    show("join", r.stdout + r.stderr)
    assert "joined as" in r.stdout and "done. This machine now reports to the hub." in r.stdout
    assert "scheduled task with administrator rights" in r.stdout
    assert (base / "python" / "python.exe").exists() and (base / "python" / "pythonw.exe").exists()

    # 2. It is in the pool, started by the task, and says what it is.
    assert _wait(lambda: reg.list() and reg.list()[0].metrics, 60)
    m = reg.list()[0]
    show("inventory", json.dumps(m.inventory, indent=1))
    assert m.inventory["os"].startswith("Windows") and m.inventory["root"] == "admin"
    assert m.inventory["shell"] in ("pwsh", "powershell")
    assert "no-task" not in m.inventory["risks"] and "login-only" not in m.inventory["risks"]
    task = subprocess.run(["schtasks", "/Query", "/TN", "1cmd agent", "/XML"], capture_output=True, text=True)
    show("task", task.stdout[-1500:] + task.stderr)
    for part in ("<BootTrigger", "<LogonType>S4U</LogonType>", "supervise boot", "<Priority>4</Priority>"):
        assert part in task.stdout, part

    def run(cmd, timeout=60):
        res = broker.submit(m.id, cmd, timeout).result(timeout + 60)
        return res.exit, (res.output or "").strip()

    # 3. Commands from the hub: as the user, with administrator rights, in their home.
    code, out = run("Write-Output $env:USERNAME; (Get-Location).Path; "
                    "([Security.Principal.WindowsPrincipal][Security.Principal.WindowsIdentity]::GetCurrent())"
                    ".IsInRole([Security.Principal.WindowsBuiltInRole]::Administrator)")
    show("exec", out)
    assert code == 0 and out.splitlines() == [m.inventory["user"], home, "True"]
    assert run("cmd /c exit 9")[0] == 9
    assert run("Start-Sleep 90", timeout=3)[0] == 124

    # 4. A job started detached outlives the agent that started it, and the agent comes back.
    marker = tmp_path / "still-running.txt"
    code, out = run(f"Start-Process -WindowStyle Hidden powershell -ArgumentList '-NoProfile','-Command',"
                    f"'Start-Sleep 25; Set-Content -Path ''{marker}'' -Value done'")
    assert code == 0, out
    old = json.loads((base / "supervisor.json").read_text())
    subprocess.run(["taskkill", "/F", "/PID", str(old["agent"])], capture_output=True)
    assert _wait(lambda: json.loads((base / "supervisor.json").read_text())["agent"] != old["agent"], 40)
    assert _wait(lambda: run("Write-Output back")[1] == "back", 60)
    assert _wait(marker.exists, 60), "the detached job died with the agent"

    # 5. A different agent.py on the hub: the agent installs it and is started again.
    installed = base / "agent.py"
    before = json.loads((base / "supervisor.json").read_text())
    installed.write_bytes(installed.read_bytes() + b"\n# an older build\n")
    assert _wait(lambda: installed.read_bytes() == AGENT_FILE.read_bytes(), 150), "the agent did not update itself"
    assert _wait(lambda: json.loads((base / "supervisor.json").read_text())["agent"] != before["agent"], 30)
    assert json.loads((base / "supervisor.json").read_text())["supervisor"] == before["supervisor"]
    assert _wait(lambda: run("Write-Output updated")[1] == "updated", 60)
    show("agent.log", (base / "agent.log").read_text(errors="replace")[-2000:])

    # 6. ssh from the hub: the hub's key, Windows' own ssh server, through the agent.
    # Start from a machine without a running ssh server (and without one at all, where Windows lets it be removed).
    show("before", run("Stop-Service sshd -Force -ErrorAction SilentlyContinue; "
                       "dism.exe /Online /Remove-Capability /CapabilityName:OpenSSH.Server~~~~0.0.1.0 /NoRestart /Quiet; "
                       "\"remove: $LASTEXITCODE\"; Get-Service sshd -ErrorAction SilentlyContinue | Format-List Name,Status; "
                       "ssh -V; Get-Content $env:ProgramData\\ssh\\sshd_config -ErrorAction SilentlyContinue | "
                       "Select-String -Pattern '^\\s*(ListenAddress|Subsystem|Match|AuthorizedKeysFile)'; "
                       "Get-ItemProperty HKLM:\\SOFTWARE\\OpenSSH -ErrorAction SilentlyContinue | Format-List DefaultShell; exit 0",
                       600)[1])
    key = tmp_path / "id_fleet"
    subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", fleetkey.KEY_COMMENT, "-f", str(key)],
                   check=True)
    pub = Path(str(key) + ".pub").read_text().strip()
    code, out = run(fleetkey.install_command(pub, m.inventory["shell"]), 600)
    show("ssh install", out)
    assert code == 0 and "\nHOSTKEY ssh-" in "\n" + out and "ok " in out
    assert run(fleetkey.install_command(pub, m.inventory["shell"]), 600)[0] == 0          # again: nothing to do
    code, out = run(fleetkey.diagnose_command(m.inventory["shell"]))
    show("ssh diagnosis", out)
    assert code == 0 and out.split() == ["DONE"]
    assert fleetkey.pin_host_keys(m.name, run(fleetkey.install_command(pub, m.inventory["shell"]), 600)[1],
                                  home=tmp_path) >= 1

    helper = tmp_path / "proxy.py"
    helper.write_text(PROXY)
    ssh = ["ssh", "-i", str(key), "-o", "IdentitiesOnly=yes", "-o", "BatchMode=yes", "-o", "ConnectTimeout=30",
           "-o", f"UserKnownHostsFile={tmp_path / '.ssh' / 'known_hosts_1cmd'}", "-o", "StrictHostKeyChecking=yes",
           "-o", f"ProxyCommand=\"{sys.executable}\" \"{helper}\" {pport} {m.name}",
           f"{m.inventory['user']}@m-{m.name}"]
    r = subprocess.run(ssh + ["echo over-ssh"], capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    show("ssh", r.stdout + r.stderr)
    assert r.returncode == 0 and "over-ssh" in r.stdout
    # `1cmd run` over ssh: one encoded PowerShell line, with the exit code of the last command.
    r = subprocess.run(ssh + [remote_command("Write-Output $env:CUDA_VISIBLE_DEVICES; cmd /c exit 6", [0, 1],
                                             m.inventory["shell"], ssh=True)],
                       capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    show("run over ssh", r.stdout + r.stderr)
    assert r.returncode == 6 and r.stdout.strip() == "0,1"
    cfg = run("Get-Content $env:ProgramData\\ssh\\sshd_config -TotalCount 3; "
              "(Get-Service sshd).StartType; (Get-Command sshd -ErrorAction SilentlyContinue).Source; "
              "(Get-CimInstance Win32_Service -Filter \"Name='sshd'\").PathName")[1]
    show("sshd_config", cfg)
    assert "ListenAddress 127.0.0.1" in cfg and "Automatic" in cfg

    # 6b. Machine to machine: link (here from the machine to itself, through the hub's relay).
    from onecmd.hub import jobs, peerlink, pool
    end = dict(next(x for x in pool.snapshot(reg) if x["name"] == m.name), origin="")
    end["login"] = end["user"]

    def agent_run(name, cmd, timeout):
        assert len(cmd) <= jobs.MAX_LOCAL, len(cmd)        # what `1cmd link` on the hub may send
        res = broker.submit(m.id, cmd, timeout).result(timeout + 60)
        return {"exit": res.exit, "output": res.output, "error": res.error}
    ok, msg = peerlink.link(end, end, reg, agent_run)
    show("link", msg + "\n" + run("Get-Content $HOME\\.ssh\\config")[1])
    assert ok, msg
    code, out = run(f"ssh -o BatchMode=yes {m.name} 'echo linked-ssh'", 120)
    show("ssh over the link", out)
    assert code == 0 and "linked-ssh" in out
    assert peerlink.unlink(end, end, reg, agent_run)[0]
    assert run(f"ssh -o BatchMode=yes -o ConnectTimeout=20 {m.name} 'echo no'", 120)[0] != 0
    assert run(fleetkey.install_command(pub, m.inventory["shell"]), 600)[0] == 0      # the hub's own key is still there
    r = subprocess.run(ssh + ["echo still-in"], capture_output=True, text=True, timeout=120, stdin=subprocess.DEVNULL)
    assert "still-in" in r.stdout, r.stderr

    # 7. Forgotten by the hub: the agent and its supervisor stop for good.
    sup = json.loads((base / "supervisor.json").read_text())
    reg.forget(m.name)

    def gone():
        out = subprocess.run(["tasklist", "/FI", f"PID eq {sup['supervisor']}", "/NH"], capture_output=True,
                             text=True).stdout
        return str(sup["supervisor"]) not in out
    assert _wait(gone, 120), "the supervisor kept running after the hub forgot the machine"

    # 8. For the record (not asserted: it needs an interactive login): the task for a user without administrator rights.
    agent = _agent("agent_win_logon")
    print("\nlogon task registered and started:", agent._win_register(str(base), agent._win_sid(), boot=False), flush=True)
    subprocess.run(["schtasks", "/Delete", "/TN", "1cmd agent", "/F"], capture_output=True)
    agent._win_stop_old(str(base))
    server.should_exit = True
