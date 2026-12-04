"""`1cmd mcp`: the pool as Model Context Protocol tools, on stdio.

Any agent that speaks MCP (Claude Code, Codex, ...) can then see what is free
and run on it without knowing ssh or this CLI.  Standard library only:
newline-delimited JSON-RPC 2.0, as the MCP stdio transport specifies.
"""
from __future__ import annotations

import json
import subprocess
import sys
from typing import Any

MAX_OUTPUT = 30_000
FILTERS = {
    "gpus": {"type": "integer", "minimum": 0, "description": "How many free GPUs are needed (0 = none)."},
    "min_vram_gb": {"type": "number", "description": "Free memory needed on each of those GPUs, in GB."},
    "gpu_model": {"type": "string", "description": "Part of a GPU model name, e.g. h100, a100, 4090."},
    "min_mem_gb": {"type": "number", "description": "Free system memory needed, in GB."},
    "min_disk_gb": {"type": "number", "description": "Free disk needed, in GB."},
    "label": {"type": "string", "description": "Only machines carrying this label (e.g. a project name)."},
    "machine": {"type": "string", "description": "Use exactly this machine instead of choosing one."},
}
TOOLS = [
    {"name": "pool_list",
     "description": "List every machine in the compute pool with what is free right now: GPUs "
                    "(model, free or busy, free memory), CPU load, free memory and disk, labels. "
                    "Usage is as of each machine's last check-in, at most about 30 seconds old.",
     "inputSchema": {"type": "object", "properties": {"label": FILTERS["label"]}}},
    {"name": "pool_pick",
     "description": "Choose a machine (and GPU indices) that meets the requirements, and hold those "
                    "GPUs for two minutes so another pick does not take them. Does not run anything.",
     "inputSchema": {"type": "object", "properties": FILTERS}},
    {"name": "pool_run",
     "description": "Run a shell command on a machine in the pool and return its output. Give "
                    "`machine`, or requirements and one is chosen; picked GPUs are passed as "
                    "CUDA_VISIBLE_DEVICES. The command runs as that machine's agent user and must "
                    "finish within timeout_s: start long jobs detached (nohup, tmux) and poll them.",
     "inputSchema": {"type": "object", "required": ["command"],
                     "properties": dict(FILTERS, command={"type": "string"},
                                        timeout_s={"type": "integer", "minimum": 1, "maximum": 600,
                                                   "description": "Default 120."})}},
]


def _choose(reg, a: dict[str, Any]):
    from onecmd.hub.cli import choose
    return choose(reg, gpus=int(a.get("gpus") or 0), vram=float(a.get("min_vram_gb") or 0),
                  mem=float(a.get("min_mem_gb") or 0), disk=float(a.get("min_disk_gb") or 0),
                  label=str(a.get("label") or ""), model=str(a.get("gpu_model") or ""),
                  on=str(a.get("machine") or ""))


def call(name: str, a: dict[str, Any], reg=None, run=subprocess.run) -> tuple[str, bool]:
    """Run one tool.  Returns (text, is_error)."""
    from onecmd.hub import pool
    from onecmd.hub.cli import _registry, remote_command, ssh_dest
    reg = reg or _registry()
    if reg is None:
        return "No machines have joined this hub yet.", True
    if name == "pool_list":
        label = str(a.get("label") or "").lower()
        snap = [m for m in pool.snapshot(reg) if not label or label in m["labels"]]
        for m in snap:
            m.pop("id", None)
        return json.dumps(snap, ensure_ascii=False), False
    if name not in ("pool_pick", "pool_run"):
        return f"Unknown tool {name!r}.", True
    if name == "pool_run" and not str(a.get("command") or "").strip():
        return "command is required.", True
    got = _choose(reg, a)
    if isinstance(got, str):
        return got[0].upper() + got[1:] + ".", True
    m, idx = got
    if name == "pool_pick":
        return json.dumps({"machine": m["name"], "gpus": idx}), False
    timeout = max(1, min(600, int(a.get("timeout_s") or 120)))
    argv = ["ssh", "-o", "BatchMode=yes", ssh_dest(m), remote_command(str(a["command"]), idx)]
    try:
        r = run(argv, capture_output=True, text=True, timeout=timeout, stdin=subprocess.DEVNULL)
    except subprocess.TimeoutExpired:
        return (f"Still running on {m['name']} after {timeout}s; the connection was closed. "
                "Start long jobs detached (nohup or tmux) and check on them."), True
    out = (r.stdout or "") + (("\n[stderr]\n" + r.stderr) if r.stderr and r.stderr.strip() else "")
    if len(out) > MAX_OUTPUT:
        out = out[:MAX_OUTPUT // 2] + f"\n... [{len(out) - MAX_OUTPUT} characters cut] ...\n" + out[-MAX_OUTPUT // 2:]
    head = f"[{m['name']}" + (f", GPU {','.join(map(str, idx))}" if idx else "") + f", exit {r.returncode}]\n"
    return head + out, r.returncode != 0


def handle(msg: dict[str, Any], reg=None) -> dict[str, Any] | None:
    mid, method, params = msg.get("id"), msg.get("method"), msg.get("params") or {}
    if mid is None:                      # a notification: nothing to answer
        return None
    ok = lambda result: {"jsonrpc": "2.0", "id": mid, "result": result}
    if method == "initialize":
        return ok({"protocolVersion": params.get("protocolVersion") or "2024-11-05",
                   "capabilities": {"tools": {}},
                   "serverInfo": {"name": "1cmd", "version": "1"},
                   "instructions": "The user's machines as one compute pool. pool_list shows what is "
                                   "free; pool_run runs a command on a machine that fits."})
    if method == "ping":
        return ok({})
    if method == "tools/list":
        return ok({"tools": TOOLS})
    if method == "tools/call":
        try:
            text, bad = call(str(params.get("name")), params.get("arguments") or {}, reg)
        except Exception as exc:                       # a tool failure is an answer, not a crash
            text, bad = f"{type(exc).__name__}: {exc}", True
        return ok({"content": [{"type": "text", "text": text}], "isError": bad})
    return {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": f"unknown method {method}"}}


def serve(stdin=None, stdout=None) -> int:
    stdin, stdout = stdin or sys.stdin, stdout or sys.stdout
    for line in stdin:
        line = line.strip()
        if not line:
            continue
        try:
            msg = json.loads(line)
        except ValueError:
            reply: Any = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": "parse error"}}
        else:
            reply = handle(msg) if isinstance(msg, dict) else None
        if reply is not None:
            stdout.write(json.dumps(reply, ensure_ascii=False) + "\n")
            stdout.flush()
    return 0
