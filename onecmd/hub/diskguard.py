"""Keep the hub's small disk from filling up.

Every pass removes what is plain waste (installer downloads Claude leaves
behind, Claude versions other than the one in use, uv's package cache) and
conversation transcripts older than KEEP_DAYS.  When the disk is fuller than
PRESSURE it also removes transcripts older than PRESSURE_KEEP_DAYS and tells
the owner; a running conversation's transcript is written to constantly, so
it is never old enough to be removed.
"""
from __future__ import annotations

import logging
import os
import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

log = logging.getLogger(__name__)

KEEP_DAYS = 30
PRESSURE = 0.85
PRESSURE_KEEP_DAYS = 3
WARN = 0.90


@dataclass
class Report:
    before: float                     # fraction of the disk used
    after: float
    freed: int = 0                    # bytes
    removed: list[str] = field(default_factory=list)


def used(path: str = "/") -> float:
    u = shutil.disk_usage(path)
    return u.used / u.total if u.total else 0.0


def _size(p: Path) -> int:
    if p.is_symlink() or p.is_file():
        try:
            return p.lstat().st_size
        except OSError:
            return 0
    total = 0
    for root, _, files in os.walk(p):
        for f in files:
            try:
                total += os.lstat(os.path.join(root, f)).st_size
            except OSError:
                pass
    return total


def _remove(p: Path, rep: Report) -> None:
    n = _size(p)
    try:
        if p.is_dir() and not p.is_symlink():
            shutil.rmtree(p)
        else:
            p.unlink()
    except OSError as exc:
        log.warning("could not remove %s: %s", p, exc)
        return
    rep.freed += n
    rep.removed.append(str(p))


def _in_use_claude(home: Path, claude_bin: str | None) -> Path | None:
    for c in (claude_bin, str(home / ".local/bin/claude")):
        if c and os.path.exists(c):
            return Path(os.path.realpath(c))
    return None


def clean(home: Path | None = None, *, claude_bin: str | None = None, disk: str = "/",
          now: float | None = None) -> Report:
    home = home or Path.home()
    now = time.time() if now is None else now
    rep = Report(before=used(disk), after=0.0)
    active = _in_use_claude(home, claude_bin)

    downloads = home / ".claude" / "downloads"
    if downloads.is_dir():
        for p in downloads.iterdir():
            if active is None or Path(os.path.realpath(p)) != active:
                _remove(p, rep)

    versions = home / ".local" / "share" / "claude" / "versions"
    if versions.is_dir() and active is not None:
        for p in versions.iterdir():
            rp = Path(os.path.realpath(p))
            if rp != active and active not in rp.parents:
                _remove(p, rep)

    uv_cache = home / ".cache" / "uv"
    if uv_cache.is_dir():
        _remove(uv_cache, rep)

    keep = PRESSURE_KEEP_DAYS if rep.before >= PRESSURE else KEEP_DAYS
    projects = home / ".claude" / "projects"
    if projects.is_dir():
        cutoff = now - keep * 86400
        for f in projects.rglob("*.jsonl"):
            try:
                old = f.stat().st_mtime < cutoff
            except OSError:
                continue
            if old:
                _remove(f, rep)
        for d in sorted(projects.rglob("*"), key=lambda p: len(p.parts), reverse=True):
            if d.is_dir():
                try:
                    d.rmdir()            # only succeeds when empty
                except OSError:
                    pass

    rep.after = used(disk)
    return rep


def notice(rep: Report) -> str | None:
    """A message for the owner, only when the disk was or still is too full."""
    if rep.before < PRESSURE and rep.after < WARN:
        return None
    mb = rep.freed / 1e6
    text = (f"Hub disk was {rep.before:.0%} full; cleaned up {mb:.0f} MB "
            f"(old Claude downloads/versions, caches, conversations older than "
            f"{PRESSURE_KEEP_DAYS} days). Now {rep.after:.0%}.")
    if rep.after >= WARN:
        text += ("\nStill nearly full: something else is using the space. "
                 "Check with `du -xsh ~/* /var/log` on the hub.")
    return text
