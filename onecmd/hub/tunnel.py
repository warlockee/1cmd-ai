"""Byte tunnels: let the hub reach a port on a machine (e.g. sshd on 22).

A machine never accepts an inbound connection. When the hub wants to reach a
port on it, the hub asks the agent (over the poll channel) to open a tunnel;
the agent dials the local port and attaches two HTTP half-streams to the hub:

  GET  /api/tunnel/{id}/down   response body = bytes going hub -> machine
  POST /api/tunnel/{id}/up     request  body = bytes going machine -> hub

The hub bridges those to a raw local connection from `1cmd connect`, which ssh
runs as its ProxyCommand. Everything is raw bytes; the hub adds no auth of its
own to the SSH stream, so the machine's own sshd still authenticates.
"""
from __future__ import annotations

import asyncio
import secrets
import time
from typing import Callable

ATTACH_TIMEOUT = 15.0        # the agent has this long to attach after being asked
CHUNK = 65536


class Tunnel:
    def __init__(self, mid: str) -> None:
        self.mid = mid
        self.to_machine: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.to_hub: asyncio.Queue[bytes | None] = asyncio.Queue()
        self.down_attached = asyncio.Event()
        self.up_attached = asyncio.Event()
        self.closed = asyncio.Event()
        self.down_attached_peer = False     # for a machine-to-machine tunnel: the asking end attached

    def close(self) -> None:
        if not self.closed.is_set():
            self.closed.set()
            self.to_machine.put_nowait(None)
            self.to_hub.put_nowait(None)


class Tunnels:
    def __init__(self, broker, clock: Callable[[], float] = time.time) -> None:
        self._broker = broker
        self._clock = clock
        self._t: dict[str, Tunnel] = {}

    def get(self, tid: str, mid: str) -> Tunnel | None:
        t = self._t.get(tid)
        return t if (t and t.mid == mid and not t.closed.is_set()) else None

    def create(self, mid: str, port: int) -> tuple[str, Tunnel]:
        tid = secrets.token_urlsafe(12)
        tun = Tunnel(mid)
        self._t[tid] = tun
        self._broker.request_tunnel(mid, {"id": tid, "port": int(port)})
        return tid, tun

    async def wait_attached(self, tun: Tunnel) -> bool:
        try:
            await asyncio.wait_for(tun.down_attached.wait(), ATTACH_TIMEOUT)
            return True
        except asyncio.TimeoutError:
            return False

    def drop(self, tid: str) -> None:
        tun = self._t.pop(tid, None)
        if tun:
            tun.close()
