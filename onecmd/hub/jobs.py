"""Remote commands: the hub queues a job, the machine's agent picks it up.

Agents hold a long poll open (POST /api/poll); a job reaches a machine within
a fraction of a second without the machine accepting any inbound connection.
State is in memory: a hub restart drops jobs in flight, which then time out.
Thread-safe, because the bot and the HTTP server may run on different loops.
"""
from __future__ import annotations

import secrets
import threading
import time
from collections import deque
from concurrent.futures import Future
from dataclasses import dataclass
from typing import Any, Callable

DEFAULT_TIMEOUT = 60
MAX_TIMEOUT = 600
MAX_CMD = 4000
MAX_LOCAL = 16000             # from the hub host itself (1cmd exec, link): its scripts are longer than a chat line
MAX_OUTPUT = 16000            # characters of output kept per job (the tail)
LISTENING_WITHIN = 75.0       # an agent that polled this recently is reachable
MAX_QUEUED = 20               # per machine


@dataclass(frozen=True)
class Result:
    exit: int | None          # None: no result (timed out waiting, or never picked up)
    output: str
    seconds: float
    error: str = ""


class Broker:
    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._queues: dict[str, deque[dict[str, Any]]] = {}
        self._tunnels: dict[str, deque[dict[str, Any]]] = {}
        self._waiting: dict[str, tuple[str, Future]] = {}      # job id -> (machine id, future)
        self._last_poll: dict[str, float] = {}

    def listening(self, mid: str) -> bool:
        with self._lock:
            return self._clock() - self._last_poll.get(mid, 0.0) <= LISTENING_WITHIN

    def submit(self, mid: str, cmd: str, timeout: int = DEFAULT_TIMEOUT) -> "Future[Result]":
        fut: Future = Future()
        job = {"id": secrets.token_urlsafe(12), "cmd": cmd,
               "timeout": max(1, min(int(timeout), MAX_TIMEOUT))}
        with self._lock:
            q = self._queues.setdefault(mid, deque())
            if len(q) >= MAX_QUEUED:
                fut.set_result(Result(None, "", 0.0, "too many commands already queued for this machine"))
                return fut
            q.append(job)
            self._waiting[job["id"]] = (mid, fut)
        return fut

    def request_tunnel(self, mid: str, info: dict[str, Any]) -> None:
        with self._lock:
            self._tunnels.setdefault(mid, deque()).append(info)

    def take(self, mid: str) -> dict[str, Any] | None:
        """Called from the agent's poll: next job for this machine, if any."""
        with self._lock:
            self._last_poll[mid] = self._clock()
            q = self._queues.get(mid)
            return q.popleft() if q else None

    def take_tunnel(self, mid: str) -> dict[str, Any] | None:
        with self._lock:
            q = self._tunnels.get(mid)
            return q.popleft() if q else None

    def finish(self, mid: str, job_id: str, exit_code: Any, output: Any, seconds: Any) -> bool:
        with self._lock:
            entry = self._waiting.get(job_id)
            if entry is None or entry[0] != mid:       # only the machine it was sent to may answer
                return False
            del self._waiting[job_id]
        try:
            code = int(exit_code)
        except (TypeError, ValueError):
            code = -1
        try:
            secs = float(seconds)
        except (TypeError, ValueError):
            secs = 0.0
        entry[1].set_result(Result(code, str(output or "")[-MAX_OUTPUT:], secs))
        return True

    def abandon(self, fut: Future, why: str) -> None:
        """Stop waiting for a job (it may still run on the machine)."""
        with self._lock:
            for job_id, (mid, f) in list(self._waiting.items()):
                if f is fut:
                    del self._waiting[job_id]
                    q = self._queues.get(mid)
                    if q:
                        self._queues[mid] = deque(j for j in q if j["id"] != job_id)
        if not fut.done():
            fut.set_result(Result(None, "", 0.0, why))

    def drop_machine(self, mid: str) -> None:
        with self._lock:
            self._queues.pop(mid, None)
            self._tunnels.pop(mid, None)
            self._last_poll.pop(mid, None)
