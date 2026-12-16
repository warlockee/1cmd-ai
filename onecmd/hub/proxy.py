"""Local raw-TCP front door for `1cmd connect`, used as ssh's ProxyCommand.

Binds 127.0.0.1 only: a connection here is already on the hub host, which is
the trusted control plane. The first line names the machine (and optional
port); the rest is raw bytes bridged to that machine through a tunnel.

A first line `!run <machine> <timeout>` instead runs a shell command on the
machine through its agent (the command is the rest of the stream, up to the
client's half-close) and answers with one JSON line: exit, output, seconds,
error. That path needs no ssh at all, so it still works when ssh does not.
"""
from __future__ import annotations

import asyncio
import json
import logging

from onecmd.hub.tunnel import CHUNK, Tunnels

log = logging.getLogger(__name__)


async def _exec(reader, writer, registry, broker, name: str, timeout: int) -> None:
    from onecmd.hub import jobs
    async def until_eof() -> bytes:
        data = b""
        while len(data) <= jobs.MAX_LOCAL * 4:
            chunk = await reader.read(65536)
            if not chunk:
                break
            data += chunk
        return data
    try:
        cmd = (await asyncio.wait_for(until_eof(), 10)).decode("utf-8", "replace")
    except asyncio.TimeoutError:
        cmd = ""
    machine = next((m for m in registry.list() if m.name == name), None)
    out = {"exit": None, "output": "", "seconds": 0.0, "error": ""}
    if broker is None:
        out["error"] = "remote commands are not enabled on this hub"
    elif not cmd.strip() or len(cmd) > jobs.MAX_LOCAL:
        out["error"] = f"the command must be 1 to {jobs.MAX_LOCAL} characters"
    elif machine is None:
        out["error"] = f"no machine named {name!r}"
    elif not machine.exec_ok:
        out["error"] = f"{name}: commands are turned off (.exec {name} on)"
    elif not machine.online(registry._clock()):
        out["error"] = f"{name} is offline"
    else:
        fut = broker.submit(machine.id, cmd, timeout)
        try:
            r = await asyncio.wait_for(asyncio.wrap_future(fut), timeout + 30)
            out = {"exit": r.exit, "output": r.output, "seconds": r.seconds, "error": r.error}
        except asyncio.TimeoutError:
            out["error"] = f"no answer from {name} within {timeout + 30} s"
    writer.write((json.dumps(out) + "\n").encode())
    await writer.drain()


async def _bridge(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                  registry, tunnels: Tunnels, broker=None) -> None:
    async def say(msg: str) -> None:
        try:
            writer.write(b"\x00onecmd: " + msg.encode() + b"\n")
            await writer.drain()
        except OSError:
            pass

    try:
        line = await asyncio.wait_for(reader.readline(), 10)
    except asyncio.TimeoutError:
        writer.close()
        return
    parts = line.decode("utf-8", "replace").split()
    if not parts:
        writer.close()
        return
    if parts[0] == "!run" and len(parts) == 3 and parts[2].isdigit():
        from onecmd.hub import jobs
        await _exec(reader, writer, registry, broker, parts[1], max(1, min(int(parts[2]), jobs.MAX_TIMEOUT)))
        writer.close()
        return
    name, port = parts[0], (int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 22)

    machine = next((m for m in registry.list() if m.name == name), None)
    now = registry._clock()
    if machine is None:
        await say(f"no machine named {name!r}")
    elif not machine.exec_ok:
        await say(f"{name}: access is turned off (.exec {name} on)")
    elif not machine.online(now):
        await say(f"{name}: offline")
    else:
        await _run_tunnel(machine.id, port, reader, writer, tunnels)
    try:
        writer.close()
    except OSError:
        pass


async def _run_tunnel(mid: str, port: int, reader, writer, tunnels: Tunnels) -> None:
    tid, tun = tunnels.create(mid, port)
    try:
        if not await tunnels.wait_attached(tun):
            writer.write(b"\x00onecmd: the machine did not open the tunnel in time\n")
            await writer.drain()
            return

        async def pump_in() -> None:          # ProxyCommand -> machine
            try:
                while True:
                    data = await reader.read(CHUNK)
                    if not data:
                        return
                    await tun.to_machine.put(data)
            finally:
                tun.close()

        async def pump_out() -> None:         # machine -> ProxyCommand
            try:
                while True:
                    chunk = await tun.to_hub.get()
                    if chunk is None:
                        return
                    writer.write(chunk)
                    await writer.drain()
            finally:
                tun.close()

        await asyncio.gather(pump_in(), pump_out(), return_exceptions=True)
    finally:
        tunnels.drop(tid)


async def start_proxy_server(host: str, port: int, registry, tunnels: Tunnels, broker=None):
    async def handle(reader, writer):
        try:
            await _bridge(reader, writer, registry, tunnels, broker)
        except Exception as exc:
            log.debug("proxy connection ended: %s", exc)
    server = await asyncio.start_server(handle, host, port)
    log.info("ssh proxy on %s:%d (ProxyCommand: 1cmd connect <machine>)", host, port)
    return server
