"""Machine registry: one-time join tokens and enrolled machines.

Secrets are never stored: join tokens and agent secrets are kept as SHA-256
digests and compared in constant time.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import re
import secrets
import sqlite3
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable

TOKEN_TTL = 15 * 60
DASH_TOKEN_TTL = 10 * 60
DASH_SESSION_TTL = 30 * 24 * 3600
PENDING_TTL = 24 * 3600       # an unanswered join request is dropped after this
MAX_PENDING = 10              # join requests waiting for an answer at one time
ONLINE_WITHIN = 90.0          # seconds since last heartbeat
HEARTBEAT_INTERVAL = 30
# Join codes are typed or pasted by hand, so they are short: 5 characters from
# an alphabet without look-alikes (no 0/o, 1/l/i).  31^5 is about 28 million;
# what keeps them from being guessed is the attempt limit below, not length.
CODE_ALPHABET = "abcdefghjkmnpqrstuvwxyz23456789"
CODE_LEN = 5
FAIL_WINDOW = 15 * 60
FAILS_PER_ORIGIN = 10         # wrong codes from one address per window
FAILS_TOTAL = 200             # wrong codes from everyone per window
_VALID_LABEL = re.compile(r"^[\w-]{1,20}$")      # letters of any script, digits, _ and -
MAX_LABELS = 8
_VALID_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,27}$")
_NAME_OK = re.compile(r"[^a-z0-9-]+")


def _digest(value: str) -> str:
    return hashlib.sha256(value.encode()).hexdigest()


def new_code() -> str:
    return "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LEN))


def normalize_code(code: str) -> str:
    return code.strip().lower()


class GuessLimiter:
    """Counts wrong join codes; in memory, per address and in total."""

    def __init__(self, clock: Callable[[], float] = time.time) -> None:
        self._clock = clock
        self._lock = threading.Lock()
        self._fails: list[tuple[float, str]] = []

    def _prune(self) -> None:
        cutoff = self._clock() - FAIL_WINDOW
        self._fails = [f for f in self._fails if f[0] >= cutoff]

    def blocked(self, origin: str) -> bool:
        with self._lock:
            self._prune()
            if len(self._fails) >= FAILS_TOTAL:
                return True
            return sum(1 for _, o in self._fails if o == origin) >= FAILS_PER_ORIGIN

    def failed(self, origin: str) -> None:
        with self._lock:
            self._prune()
            if len(self._fails) < FAILS_TOTAL * 2:
                self._fails.append((self._clock(), origin))


# Cloud region -> short place name used in machine names.
_PLACES = (("us-", "us"), ("ca-", "ca"), ("eu-", "eu"), ("ap-southeast-1", "sg"),
           ("ap-southeast-2", "au"), ("ap-northeast-2", "kr"), ("ap-northeast-", "jp"),
           ("ap-east-", "hk"), ("ap-south-", "in"), ("cn-", "cn"), ("sa-", "br"),
           ("me-", "me"), ("af-", "za"), ("il-", "il"), ("mx-", "mx"))
_GPU_MODEL = re.compile(r"\b([A-Z]{1,2}\d{2,4}[A-Z]?)\b")


def gpu_short(model: str) -> str:
    """'NVIDIA H100 80GB HBM3' -> 'h100', 'NVIDIA RTX PRO 6000 Blackwell ...' -> 'p6k', 'AMD Radeon RX 7600 XT' -> '7600xt'."""
    m = model.upper().replace("NVIDIA", "").replace("GEFORCE", "").replace("AMD", "").replace("RADEON", "")
    rx = re.search(r"\bRX\s+(\d{3,4})\s*(XTX|XT)?\b", m)
    if rx:
        return rx.group(1) + (rx.group(2) or "").lower()
    pro = re.search(r"RTX\s+PRO\s+(\d)000", m)
    if pro:
        return f"p{pro.group(1)}k"
    rtx = re.search(r"RTX\s+(?:A)?(\d{4})", m)
    if rtx and not _GPU_MODEL.search(m.replace("RTX", "")):
        return rtx.group(1)
    found = _GPU_MODEL.search(m)
    if found:
        return found.group(1).lower()
    return re.sub(r"[^a-z0-9]", "", m.lower())[:8] or "gpu"


def place(region: str) -> str:
    for prefix, short in _PLACES:
        if region.startswith(prefix):
            return short
    return ""


def auto_name(inventory: dict[str, Any]) -> str:
    """<place>-<gpu>x<count>, or <place>-cpu<cores>; place only when known."""
    gpus = [g.get("name", "") for g in inventory.get("gpus") or [] if isinstance(g, dict)]
    if gpus:
        what = f"{gpu_short(max(set(gpus), key=gpus.count))}x{len(gpus)}"
    else:
        cores = inventory.get("cpus")
        what = f"cpu{cores}" if isinstance(cores, int) and cores > 0 else ""
    where = place(str(inventory.get("cloud_region") or ""))
    name = "-".join(p for p in (where, what) if p)
    return name if name and _VALID_NAME.match(name) else clean_name(str(inventory.get("hostname", "")))


def clean_name(hostname: str) -> str:
    name = _NAME_OK.sub("-", (hostname or "").split(".")[0].lower()).strip("-")[:28]
    return name or "machine"


@dataclass(frozen=True)
class Machine:
    id: str
    name: str
    joined_at: float
    last_seen: float
    inventory: dict[str, Any]
    approved: bool = True
    origin: str = ""              # address the join request came from
    metrics: dict[str, Any] | None = None   # latest usage the agent reported
    labels: tuple[str, ...] = ()            # owner-assigned groups, e.g. "company"
    exec_ok: bool = True                    # may the owner run commands on it from the hub
    rejoined: bool = False                  # this join reused the machine's existing entry

    def online(self, now: float) -> bool:
        return now - self.last_seen <= ONLINE_WITHIN


def summarize(inv: dict[str, Any]) -> str:
    parts: list[str] = []
    gpus = inv.get("gpus") or []
    if gpus:
        counts: dict[tuple[str, int], int] = {}
        for g in gpus:
            key = (str(g.get("name", "GPU")), int(g.get("vram_mb", 0)))
            counts[key] = counts.get(key, 0) + 1
        parts += [f"{n}× {name} {round(vram / 1024)}GB" for (name, vram), n in counts.items()]
    else:
        parts.append("no GPU")
    if inv.get("cpus"):
        parts.append(f"{inv['cpus']} cpu")
    if inv.get("mem_mb"):
        parts.append(f"{round(inv['mem_mb'] / 1024)} GB RAM")
    if inv.get("disk_total_gb"):
        parts.append(f"{inv.get('disk_free_gb', 0)} GB free disk")
    parts.append(f"docker {inv['docker']}" if inv.get("docker") else "no docker")
    if inv.get("video_devices"):
        parts.append(f"{len(inv['video_devices'])} camera device(s)")
    if inv.get("os"):
        parts.append(str(inv["os"]))
    return " · ".join(parts)


def _pct(used: Any, total: Any) -> int | None:
    try:
        return round(100 * float(used) / float(total)) if total else None
    except (TypeError, ValueError):
        return None


def summarize_usage(metrics: dict[str, Any] | None) -> str:
    """One line of current usage, e.g. 'GPU 3/8 busy · CPU 12% · RAM 40% · disk 97%'."""
    if not metrics:
        return ""
    parts: list[str] = []
    gpus = [g for g in (metrics.get("gpus") or []) if isinstance(g, dict)]
    if gpus:
        busy = sum(1 for g in gpus if gpu_busy(g))
        parts.append(f"GPU {busy}/{len(gpus)} busy")
    if isinstance(metrics.get("cpu"), (int, float)):
        parts.append(f"CPU {round(metrics['cpu'])}%")
    mem = _pct(metrics.get("mem_used_mb"), metrics.get("mem_total_mb"))
    if mem is not None:
        parts.append(f"RAM {mem}%")
    disk = _pct(metrics.get("disk_used_gb"), metrics.get("disk_total_gb"))
    if disk is not None:
        parts.append(f"disk {disk}%" + (" (!)" if disk >= 90 else ""))
    return " · ".join(parts)


def gpu_busy(g: dict[str, Any]) -> bool:
    """A GPU counts as in use when it is computing or holds real memory."""
    util = g.get("util") or 0
    mem = _pct(g.get("mem_used_mb"), g.get("mem_total_mb")) or 0
    return util >= 10 or mem >= 10


class Registry:
    def __init__(self, db_path: str, *, clock: Callable[[], float] = time.time,
                 invite_approval: bool = False) -> None:
        self._invite_approval = invite_approval   # True: invite joins wait for .approve
        self._conn = sqlite3.connect(db_path, check_same_thread=False)
        self._lock = threading.Lock()
        self._clock = clock
        self._conn.executescript(
            "CREATE TABLE IF NOT EXISTS machines(id TEXT PRIMARY KEY, name TEXT UNIQUE,"
            " secret_hash TEXT, joined_at REAL, last_seen REAL, inventory TEXT);"
            "CREATE TABLE IF NOT EXISTS join_tokens(token_hash TEXT PRIMARY KEY, expires_at REAL);"
            "CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY, value TEXT);")
        cols = {r[1] for r in self._conn.execute("PRAGMA table_info(machines)")}
        if "approved" not in cols:
            self._conn.execute("ALTER TABLE machines ADD COLUMN approved INTEGER NOT NULL DEFAULT 1")
            self._conn.execute("ALTER TABLE machines ADD COLUMN origin TEXT NOT NULL DEFAULT ''")
        if "exec_ok" not in cols:
            self._conn.execute("ALTER TABLE machines ADD COLUMN exec_ok INTEGER NOT NULL DEFAULT 1")
        if "labels" not in cols:
            self._conn.execute("ALTER TABLE machines ADD COLUMN labels TEXT NOT NULL DEFAULT '[]'")
        if "metrics" not in cols:
            self._conn.execute("ALTER TABLE machines ADD COLUMN metrics TEXT")
        self._conn.executescript(
            "CREATE TABLE IF NOT EXISTS dash_tokens(token_hash TEXT PRIMARY KEY, expires_at REAL);"
            "CREATE TABLE IF NOT EXISTS dash_sessions(sid_hash TEXT PRIMARY KEY, expires_at REAL);")
        self._conn.commit()

    # -- dashboard login (link from the bot -> browser session) -----------------

    def new_dash_token(self) -> str:
        token, now = secrets.token_urlsafe(24), self._clock()
        with self._lock:
            self._conn.execute("DELETE FROM dash_tokens WHERE expires_at < ?", (now,))
            self._conn.execute("INSERT INTO dash_tokens VALUES(?, ?)", (_digest(token), now + DASH_TOKEN_TTL))
            self._conn.commit()
        return token

    def dash_token_valid(self, token: str) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT expires_at FROM dash_tokens WHERE token_hash = ?",
                                     (_digest(token),)).fetchone()
        return row is not None and row[0] >= self._clock()

    def redeem_dash_token(self, token: str) -> str | None:
        """Consume a login token; returns a new session id, or None."""
        now = self._clock()
        with self._lock:
            cur = self._conn.execute("DELETE FROM dash_tokens WHERE token_hash = ? AND expires_at >= ?",
                                     (_digest(token), now))
            if cur.rowcount != 1:
                self._conn.commit()
                return None
            sid = secrets.token_urlsafe(32)
            self._conn.execute("DELETE FROM dash_sessions WHERE expires_at < ?", (now,))
            self._conn.execute("INSERT INTO dash_sessions VALUES(?, ?)", (_digest(sid), now + DASH_SESSION_TTL))
            self._conn.commit()
        return sid

    def dash_session_valid(self, sid: str) -> bool:
        if not sid:
            return False
        with self._lock:
            row = self._conn.execute("SELECT expires_at FROM dash_sessions WHERE sid_hash = ?",
                                     (_digest(sid),)).fetchone()
        return row is not None and row[0] >= self._clock()

    def end_dash_sessions(self) -> int:
        with self._lock:
            cur = self._conn.execute("DELETE FROM dash_sessions")
            self._conn.execute("DELETE FROM dash_tokens")
            self._conn.commit()
        return cur.rowcount

    # -- standing invite (reusable link; joins through it need approval) ------

    def invite_key(self) -> str | None:
        with self._lock:
            row = self._conn.execute("SELECT value FROM settings WHERE key = 'invite'").fetchone()
        return row[0] if row and row[0] else None

    def reset_invite(self) -> str:
        """Create or replace the invite key.  The old link stops working."""
        key = new_code()
        while self.token_valid(key):
            key = new_code()
        with self._lock:
            self._conn.execute("INSERT OR REPLACE INTO settings VALUES('invite', ?)", (key,))
            self._conn.commit()
        return key

    def disable_invite(self) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM settings WHERE key = 'invite'")
            self._conn.commit()

    # -- peer links: machine A may reach a port on machine B through the hub --

    def _links(self) -> set[tuple[str, str]]:
        with self._lock:
            row = self._conn.execute("SELECT value FROM settings WHERE key = 'peer_links'").fetchone()
        try:
            return {(a, b) for a, b in json.loads(row[0])} if row and row[0] else set()
        except (ValueError, TypeError):
            return set()

    def _save_links(self, links: set[tuple[str, str]]) -> None:
        with self._lock:
            self._conn.execute("INSERT OR REPLACE INTO settings VALUES('peer_links', ?)",
                               (json.dumps(sorted(links)),))
            self._conn.commit()

    def add_peer_link(self, src_id: str, dst_id: str) -> None:
        self._save_links(self._links() | {(src_id, dst_id)})

    def remove_peer_link(self, src_id: str, dst_id: str) -> None:
        self._save_links(self._links() - {(src_id, dst_id)})

    def peer_linked(self, src_id: str, dst_id: str) -> bool:
        return (src_id, dst_id) in self._links()

    def peer_links(self) -> list[tuple[str, str]]:
        """(from, to) machine names, for machines that still exist."""
        names = {m.id: m.name for m in self.list()}
        return sorted((names[a], names[b]) for a, b in self._links() if a in names and b in names)

    def link_valid(self, token: str) -> bool:
        token = normalize_code(token)
        key = self.invite_key()
        if key and hmac.compare_digest(key.encode(), token.encode()):
            return True
        return self.token_valid(token)

    # -- join tokens --------------------------------------------------------

    def new_token(self) -> str:
        now = self._clock()
        token = new_code()
        while self.link_valid(token):          # never hand out a code that is live
            token = new_code()
        with self._lock:
            self._conn.execute("DELETE FROM join_tokens WHERE expires_at < ?", (now,))
            self._conn.execute("INSERT INTO join_tokens VALUES(?, ?)",
                               (_digest(token), now + TOKEN_TTL))
            self._conn.commit()
        return token

    def token_valid(self, token: str) -> bool:
        token = normalize_code(token)
        with self._lock:
            row = self._conn.execute("SELECT expires_at FROM join_tokens WHERE token_hash = ?",
                                     (_digest(token),)).fetchone()
        return row is not None and row[0] >= self._clock()

    # -- machines -----------------------------------------------------------

    def join(self, token: str, inventory: dict[str, Any],
             origin: str = "", previous: str | None = None) -> tuple[Machine, str] | None | str:
        """Enrol a machine.

        A one-time token (from .join) enrols it at once, and so does the
        standing invite key, unless invite_approval is on: then it enrols the
        machine as *pending* until the owner approves it.
        One machine has one entry, however often the join line is run on it.
        It keeps its entry (name, labels, settings) and only gets a new secret when
          - *previous*, the 'id.secret' it already holds, is still valid, or
          - its machine_uid matches an entry that is not checking in any more
            (credentials lost: reinstall, wiped ~/.1cmd).  An entry with that uid
            that is still checking in is a different machine made from the same
            disk image, so then a new entry is added.
        Returns (machine, secret); None if the token is not accepted; "full"
        if too many requests are already waiting.
        """
        now = self._clock()
        token = normalize_code(token)
        invite = self.invite_key()
        with self._lock:
            self._conn.execute("DELETE FROM machines WHERE approved = 0 AND joined_at < ?",
                               (now - PENDING_TTL,))
            cur = self._conn.execute(
                "DELETE FROM join_tokens WHERE token_hash = ? AND expires_at >= ?",
                (_digest(token), now))
            approved = cur.rowcount == 1
            if not approved:
                if not (invite and hmac.compare_digest(invite.encode(), token.encode())):
                    self._conn.commit()
                    return None            # unknown, expired or already used
                approved = not self._invite_approval
            if not approved:
                waiting = self._conn.execute(
                    "SELECT COUNT(*) FROM machines WHERE approved = 0").fetchone()[0]
                if waiting >= MAX_PENDING:
                    self._conn.commit()
                    return "full"
            same = None                       # (id, name, joined_at, approved) of this machine's entry
            old_id, _, old_secret = (previous or "").partition(".")
            if old_id and old_secret:
                row = self._conn.execute(
                    "SELECT secret_hash, name, joined_at, approved FROM machines WHERE id = ?",
                    (old_id,)).fetchone()
                if row and hmac.compare_digest(row[0], _digest(old_secret)):
                    same = (old_id, row[1], row[2], row[3])
            uid = inventory.get("machine_uid")
            if same is None and isinstance(uid, str) and len(uid) >= 16:
                for rid, rname, rjoined, rapproved, rseen, rinv in self._conn.execute(
                        "SELECT id, name, joined_at, approved, last_seen, inventory FROM machines"
                        " ORDER BY last_seen DESC"):
                    try:
                        known = json.loads(rinv or "{}").get("machine_uid")
                    except ValueError:
                        continue
                    if known == uid and now - rseen > ONLINE_WITHIN:
                        same = (rid, rname, rjoined, rapproved)
                        break
            if same is not None:
                secret = secrets.token_urlsafe(32)
                approved = bool(same[3]) or approved
                self._conn.execute(
                    "UPDATE machines SET secret_hash = ?, last_seen = ?, inventory = ?,"
                    " approved = ?, origin = ? WHERE id = ?",
                    (_digest(secret), now, json.dumps(inventory), int(approved), origin[:64], same[0]))
                self._conn.commit()
                return Machine(same[0], same[1], same[2], now, inventory, approved, origin[:64],
                               rejoined=True), secret
            base = auto_name(inventory)
            taken = {r[0] for r in self._conn.execute("SELECT name FROM machines")}
            name, n = base, 1
            while name in taken:
                n += 1
                name = f"{base}-{n}"
            mid, secret = secrets.token_hex(8), secrets.token_urlsafe(32)
            self._conn.execute(
                "INSERT INTO machines(id, name, secret_hash, joined_at, last_seen, inventory,"
                " approved, origin) VALUES(?,?,?,?,?,?,?,?)",
                (mid, name, _digest(secret), now, now, json.dumps(inventory),
                 int(approved), origin[:64]))
            self._conn.commit()
        return Machine(mid, name, now, now, inventory, approved, origin[:64]), secret

    def approve(self, name: str) -> bool:
        with self._lock:
            cur = self._conn.execute(
                "UPDATE machines SET approved = 1 WHERE name = ? AND approved = 0", (name,))
            self._conn.commit()
        return cur.rowcount == 1

    def is_approved(self, mid: str) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT approved FROM machines WHERE id = ?", (mid,)).fetchone()
        return bool(row and row[0])

    def authenticate(self, bearer: str) -> str | None:
        """Return the machine id for an 'id.secret' credential, else None."""
        mid, _, secret = bearer.partition(".")
        if not mid or not secret:
            return None
        with self._lock:
            row = self._conn.execute("SELECT secret_hash FROM machines WHERE id = ?",
                                     (mid,)).fetchone()
        # Compare against a dummy when the id is unknown so timing is the same.
        expected = row[0] if row else _digest("")
        ok = hmac.compare_digest(expected, _digest(secret))
        return mid if (ok and row) else None

    def heartbeat(self, mid: str, inventory: dict[str, Any] | None,
                  metrics: dict[str, Any] | None = None) -> None:
        sets, args = ["last_seen = ?"], [self._clock()]
        if inventory is not None:
            sets.append("inventory = ?")
            args.append(json.dumps(inventory))
        if metrics is not None:
            sets.append("metrics = ?")
            args.append(json.dumps(metrics))
        with self._lock:
            self._conn.execute(f"UPDATE machines SET {', '.join(sets)} WHERE id = ?", (*args, mid))
            self._conn.commit()

    def list(self, pending: bool = False) -> list[Machine]:
        """Machines in the fleet; with *pending*, the ones waiting for approval instead."""
        with self._lock:
            rows = self._conn.execute(
                "SELECT id, name, joined_at, last_seen, inventory, approved, origin, metrics, labels, exec_ok"
                " FROM machines WHERE approved = ? ORDER BY name", (0 if pending else 1,)
            ).fetchall()
        out = []
        for mid, name, joined, seen, inv, approved, origin, met, lab, exec_ok in rows:
            try:
                data = json.loads(inv or "{}")
            except ValueError:
                data = {}
            try:
                usage = json.loads(met) if met else None
            except ValueError:
                usage = None
            try:
                labels = tuple(x for x in json.loads(lab or "[]") if isinstance(x, str))
            except ValueError:
                labels = ()
            out.append(Machine(mid, name, joined, seen, data, bool(approved), origin,
                               usage if isinstance(usage, dict) else None, labels, bool(exec_ok)))
        return out

    def label(self, name: str, add: list[str] = (), remove: list[str] = ()) -> tuple[str, ...] | str:
        """Add/remove labels on a machine.  Returns its labels, or why not."""
        add = [a.lower() for a in add]
        remove = {r.lower() for r in remove}
        for a in add:
            if not _VALID_LABEL.match(a):
                return f"Label {a!r}: letters, digits, - and _ only (max 20)."
        with self._lock:
            row = self._conn.execute("SELECT labels FROM machines WHERE name = ?", (name,)).fetchone()
            if row is None:
                return f"No machine named {name!r}. See .machines"
            try:
                current = [x for x in json.loads(row[0] or "[]") if isinstance(x, str)]
            except ValueError:
                current = []
            labels = [x for x in current if x not in remove]
            labels += [a for a in dict.fromkeys(add) if a not in labels]
            if len(labels) > MAX_LABELS:
                return f"A machine can have at most {MAX_LABELS} labels."
            self._conn.execute("UPDATE machines SET labels = ? WHERE name = ?",
                               (json.dumps(labels, ensure_ascii=False), name))
            self._conn.commit()
        return tuple(labels)

    def set_exec(self, name: str, allowed: bool) -> bool:
        with self._lock:
            cur = self._conn.execute("UPDATE machines SET exec_ok = ? WHERE name = ?",
                                     (int(allowed), name))
            self._conn.commit()
        return cur.rowcount == 1

    def may_exec(self, mid: str) -> bool:
        with self._lock:
            row = self._conn.execute("SELECT approved, exec_ok FROM machines WHERE id = ?",
                                     (mid,)).fetchone()
        return bool(row and row[0] and row[1])

    def rename(self, old: str, new: str) -> str | None:
        """Rename a machine.  Returns None on success, else why not."""
        if not _VALID_NAME.match(new):
            return "Names: lowercase letters, digits and '-', starting with a letter or digit (max 28)."
        with self._lock:
            if self._conn.execute("SELECT 1 FROM machines WHERE name = ?", (new,)).fetchone():
                return f"There is already a machine named {new}."
            cur = self._conn.execute("UPDATE machines SET name = ? WHERE name = ?", (new, old))
            self._conn.commit()
        return None if cur.rowcount == 1 else f"No machine named {old!r}. See .machines"

    def forget(self, name: str) -> bool:
        with self._lock:
            cur = self._conn.execute("DELETE FROM machines WHERE name = ?", (name,))
            self._conn.commit()
        return cur.rowcount == 1
