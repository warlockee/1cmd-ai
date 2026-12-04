"""The fleet as one pool of compute: what is free right now, and where to run.

snapshot() is the single description of the pool used by `1cmd ls`,
`1cmd pick`, `1cmd run` and the MCP tools.  Usage comes from each agent's
last check-in (every 30 s), so "free" means free as of that check-in; picks
are also held for two minutes (Registry.claim_gpus) so that jobs started
close together land on different GPUs.
"""
from __future__ import annotations

from typing import Any

from onecmd.hub.machines import Registry, gpu_busy, gpu_short


def _gb(mb: Any) -> float | None:
    return round(mb / 1024, 1) if isinstance(mb, (int, float)) else None


def snapshot(reg: Registry) -> list[dict[str, Any]]:
    now, claims = reg._clock(), reg.claimed_gpus()
    out = []
    for m in reg.list():
        inv, mt = m.inventory or {}, m.metrics or {}
        online = m.online(now)
        models = [g.get("name", "") for g in inv.get("gpus") or [] if isinstance(g, dict)]
        held = claims.get(m.id, set())
        gpus = []
        for i, g in enumerate(x for x in (mt.get("gpus") or []) if isinstance(x, dict)):
            idx = g.get("index", i)
            total, used = g.get("mem_total_mb"), g.get("mem_used_mb") or 0
            gpus.append({
                "index": idx,
                "model": gpu_short(models[i]) if i < len(models) and models[i] else "gpu",
                "free": online and not gpu_busy(g) and idx not in held,
                "held": idx in held,
                "util_pct": g.get("util"),
                "vram_free_gb": _gb(total - used) if isinstance(total, (int, float)) else None,
                "vram_total_gb": _gb(total),
            })
        mem_t, mem_u = mt.get("mem_total_mb"), mt.get("mem_used_mb")
        disk_t, disk_u = mt.get("disk_total_gb"), mt.get("disk_used_gb")
        out.append({
            "name": m.name, "id": m.id, "online": online, "access": bool(m.exec_ok),
            "user": inv.get("user") or "", "labels": list(m.labels),
            "seen_s_ago": max(0, round(now - m.last_seen)),
            "cpus": inv.get("cpus"), "cpu_pct": mt.get("cpu"),
            "mem_free_gb": _gb(mem_t - mem_u) if isinstance(mem_t, (int, float)) and isinstance(mem_u, (int, float)) else None,
            "mem_total_gb": _gb(mem_t),
            "disk_free_gb": disk_t - disk_u if isinstance(disk_t, (int, float)) and isinstance(disk_u, (int, float)) else None,
            "disk_total_gb": disk_t,
            "gpus_total": len(gpus), "gpus_free": sum(g["free"] for g in gpus), "gpus": gpus,
        })
    return out


def pick(snap: list[dict[str, Any]], *, gpus: int = 0, vram_gb: float = 0, mem_gb: float = 0,
         disk_gb: float = 0, label: str = "", model: str = "", name: str = ""
         ) -> tuple[dict[str, Any], list[int]] | str:
    """Choose a machine (and GPU indices) that meets the request, or say why none does.

    Among machines that fit, take the one with the fewest free GPUs left over
    (keeps big machines whole for big jobs), then the least busy CPU.  A job
    that asks for no GPU prefers machines that have none.
    """
    label, model = label.lower(), model.lower()
    fits, reasons = [], {"offline": 0, "access off": 0, "label": 0, "gpus": 0, "memory": 0, "disk": 0}
    for m in snap:
        if name and m["name"] != name:
            continue
        if label and label not in m["labels"]:
            reasons["label"] += 1
            continue
        if not m["online"]:
            reasons["offline"] += 1
            continue
        if not m["access"]:
            reasons["access off"] += 1
            continue
        free = [g for g in m["gpus"] if g["free"] and (not model or model in g["model"])
                and (not vram_gb or (g["vram_free_gb"] or 0) >= vram_gb)]
        if len(free) < gpus:
            reasons["gpus"] += 1
            continue
        if mem_gb and (m["mem_free_gb"] or 0) < mem_gb:
            reasons["memory"] += 1
            continue
        if disk_gb and (m["disk_free_gb"] or 0) < disk_gb:
            reasons["disk"] += 1
            continue
        # A job that needs no GPU goes to a machine without GPUs when one fits.
        fits.append((len(free) - gpus if gpus else m["gpus_total"], m["cpu_pct"] or 0, m["name"], m, free))
    if not fits:
        if name and not any(m["name"] == name for m in snap):
            return f"no machine named {name!r}"
        why = ", ".join(f"{n} {k}" for k, n in reasons.items() if n) or "the pool is empty"
        return ("nothing in the pool fits right now (" + why.replace(" gpus", " without enough free GPUs")
                .replace(" memory", " short of memory").replace(" disk", " short of disk")
                .replace(" label", " without that label") + ")")
    fits.sort(key=lambda f: f[:3])
    _, _, _, m, free = fits[0]
    return m, [g["index"] for g in free[:gpus]]


def table(snap: list[dict[str, Any]]) -> str:
    rows = [("MACHINE", "STATE", "GPU FREE", "VRAM FREE", "CPU", "MEM FREE", "DISK FREE", "LABELS")]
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
                     f(m["mem_free_gb"], "GB"), f(m["disk_free_gb"], "GB"), ",".join(m["labels"]) or "-"))
    widths = [max(len(r[i]) for r in rows) for i in range(len(rows[0]))]
    return "\n".join("  ".join(c.ljust(w) for c, w in zip(r, widths)).rstrip() for r in rows)
