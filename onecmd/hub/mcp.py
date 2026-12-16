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
LABEL = {"type": "string", "description": "Only machines carrying this label (e.g. a project name)."}
TOOLS = [
    {"name": "pool_list",
     "description": "List every machine in the compute pool with what is free right now: GPUs "
                    "(index, model, free or busy, free memory), CPU load, free memory and disk, "
                    "labels. Usage is as of each machine's last check-in, at most about 30 seconds "
                    "old. Nothing is scheduled automatically: choose a machine and GPUs from this "
                    "list (or use the ones the user named) and pass them to pool_run.",
     "inputSchema": {"type": "object", "properties": {"label": LABEL}}},
    {"name": "pool_run",
     "description": "Run a shell command on the named machine and return its output. `gpus` lists "
                    "the GPU indices to use; they are passed as CUDA_VISIBLE_DEVICES. The command "
                    "runs as that machine's agent user and must finish within timeout_s: start "
                    "long jobs detached (nohup, tmux) and poll them.",
     "inputSchema": {"type": "object", "required": ["machine", "command"],
                     "properties": {"machine": {"type": "string", "description": "A machine name from pool_list."},
                                    "command": {"type": "string"},
                                    "gpus": {"type": "array", "items": {"type": "integer", "minimum": 0},
                                             "description": "GPU indices on that machine, e.g. [0, 1]."},
                                    "timeout_s": {"type": "integer", "minimum": 1, "maximum": 600,
                                                  "description": "Default 120."}}}},
]


def call(name: str, a: dict[str, Any], reg=None, run=subprocess.run) -> tuple[str, bool]:
    """Run one tool.  Returns (text, is_error)."""
    from onecmd.hub import pool
    from onecmd.hub.cli import _registry, find, parse_gpus, remote_command, ssh_dest
    reg = reg or _registry()
    if reg is None:
        return "No machines have joined this hub yet.", True
    if name == "pool_list":
        label = str(a.get("label") or "").lower()
        snap = [m for m in pool.snapshot(reg) if not label or label in m["labels"]]
        for m in snap:
            m.pop("id", None)
        return json.dumps(snap, ensure_ascii=False), False
    if name != "pool_run":
        return f"Unknown tool {name!r}.", True
    if not str(a.get("command") or "").strip() or not str(a.get("machine") or "").strip():
        return "machine and command are required.", True
    raw = a.get("gpus") or []
    idx = parse_gpus(",".join(map(str, raw))) if raw else []
    if idx is None or not isinstance(raw, list):
        return "gpus must be a list of GPU indices, e.g. [0, 1].", True
    m = find(reg, str(a["machine"]))
    if isinstance(m, str):
        return m[0].upper() + m[1:] + ".", True
    timeout = max(1, min(600, int(a.get("timeout_s") or 120)))
    argv = ["ssh", "-o", "BatchMode=yes", ssh_dest(m), remote_command(str(a["command"]), idx, m["shell"], ssh=True)]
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
                                   "free; pool_run runs a command on the machine you name."})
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
