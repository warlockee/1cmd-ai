"""The fleet as one pool of compute: what is free right now.

snapshot() is the single description of the pool used by `1cmd ls` and the
MCP tools.  Usage comes from each agent's last check-in (every 30 s).  There
is no scheduler here on purpose: whoever uses the pool says which machine and
which GPUs.
"""
from __future__ import annotations

from typing import Any

from onecmd.hub.machines import Registry, gpu_busy, gpu_short


def _gb(mb: Any) -> float | None:
    return round(mb / 1024, 1) if isinstance(mb, (int, float)) else None


def snapshot(reg: Registry) -> list[dict[str, Any]]:
    now = reg._clock()
    out = []
    for m in reg.list():
        inv, mt = m.inventory or {}, m.metrics or {}
        online = m.online(now)
        models = [g.get("name", "") for g in inv.get("gpus") or [] if isinstance(g, dict)]
        gpus = []
        for i, g in enumerate(x for x in (mt.get("gpus") or []) if isinstance(x, dict)):
            idx = g.get("index", i)
            total, used = g.get("mem_total_mb"), g.get("mem_used_mb") or 0
            gpus.append({
                "index": idx,
                "model": gpu_short(models[i]) if i < len(models) and models[i] else "gpu",
                "free": online and not gpu_busy(g),
                "util_pct": g.get("util"),
                "vram_free_gb": _gb(total - used) if isinstance(total, (int, float)) else None,
                "vram_total_gb": _gb(total),
            })
        mem_t, mem_u = mt.get("mem_total_mb"), mt.get("mem_used_mb")
        disk_t, disk_u = mt.get("disk_total_gb"), mt.get("disk_used_gb")
        out.append({
            "name": m.name, "id": m.id, "online": online, "access": bool(m.exec_ok),
            "user": inv.get("user") or "", "labels": list(m.labels),
            "os": inv.get("os") or "", "shell": inv.get("shell") or "sh",      # sh, or powershell/pwsh on Windows
            # "root": the agent is root; "sudo": sudo needs no password; "admin": a
            # Windows agent with administrator rights; "": none of these
            "root": "root" if inv.get("user") == "root" else (inv.get("root") or ""),
            "risks": [r for r in inv.get("risks") or [] if isinstance(r, str)][:8],
            "seen_s_ago": max(0, round(now - m.last_seen)),
            "cpus": inv.get("cpus"), "cpu_pct": mt.get("cpu"),
            "mem_free_gb": _gb(mem_t - mem_u) if isinstance(mem_t, (int, float)) and isinstance(mem_u, (int, float)) else None,
            "mem_total_gb": _gb(mem_t),
            "disk_free_gb": disk_t - disk_u if isinstance(disk_t, (int, float)) and isinstance(disk_u, (int, float)) else None,
            "disk_total_gb": disk_t,
            "gpus_total": len(gpus), "gpus_free": sum(g["free"] for g in gpus), "gpus": gpus,
        })
    return out


def table(snap: list[dict[str, Any]]) -> str:
    rows = [("MACHINE", "STATE", "GPU FREE", "VRAM FREE", "CPU", "MEM FREE", "DISK FREE", "USER", "LABELS")]
    for m in snap:
        state = "offline" if not m["online"] else ("access off" if not m["access"] else "online")
        if m["gpus_total"]:
            kinds = sorted({g["model"] for g in m["gpus"]})
            gpu = f"{m['gpus_free']}/{m['gpus_total']} {'+'.join(kinds)}"
            vf = [g["vram_free_gb"] for g in m["gpus"] if g["free"] and g["vram_free_gb"] is not None]
            vram = f"{round(max(vf))} GB each" if vf else "-"
        else:
            gpu, vram = "-", "-"
        f = lambda v, unit: "-" if v is None else f"{round(v)} {unit}"
        rows.append((m["name"], state, gpu, vram,
                     "-" if m["cpu_pct"] is None else f"{round(m['cpu_pct'])}% of {m['cpus']}",
                     f(m["mem_free_gb"], "GB"), f(m["disk_free_gb"], "GB"),
                     (m["user"] or "-") + ("+" + m["root"] if m["root"] in ("sudo", "admin") else ""),
                     ",".join(m["labels"]) or "-"))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return "\n".join("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in rows)
