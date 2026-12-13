"""SQLite store: logs, error fingerprints, the ticket board and its timeline.

One connection shared across threads behind a lock; WAL so the dashboard's reads
never wait on a writer. Small on purpose: the board is the only state that must
survive a restart, the log table is a capped ring kept for context and training.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

LOG_RETENTION = 50_000

SCHEMA = """
CREATE TABLE IF NOT EXISTS logs (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts REAL NOT NULL,
    project TEXT NOT NULL,
    source TEXT NOT NULL,
    level TEXT,
    text TEXT NOT NULL,
    fingerprint TEXT,
    verdict TEXT,
    tier TEXT,
    confidence REAL
);
CREATE INDEX IF NOT EXISTS logs_fp ON logs(project, fingerprint);

CREATE TABLE IF NOT EXISTS fingerprints (
    project TEXT NOT NULL,
    fp TEXT NOT NULL,
    template TEXT NOT NULL,
    sample TEXT NOT NULL,
    verdict TEXT,
    kind TEXT,
    title TEXT,
    reason TEXT,
    tier TEXT,
    confidence REAL,
    human INTEGER NOT NULL DEFAULT 0,
    count INTEGER NOT NULL DEFAULT 0,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL,
    ticket_id INTEGER,
    PRIMARY KEY (project, fp)
);

CREATE TABLE IF NOT EXISTS tickets (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    project TEXT NOT NULL,
    fingerprint TEXT NOT NULL,
    title TEXT NOT NULL,
    kind TEXT NOT NULL DEFAULT 'code',
    severity TEXT NOT NULL DEFAULT 'error',
    status TEXT NOT NULL DEFAULT 'new',
    occurrences INTEGER NOT NULL DEFAULT 1,
    first_seen REAL NOT NULL,
    last_seen REAL NOT NULL,
    sample TEXT NOT NULL,
    reason TEXT,
    branch TEXT,
    pr_url TEXT,
    report TEXT,
    result TEXT,
    cost_usd REAL NOT NULL DEFAULT 0,
    error TEXT,
    recurrence_of INTEGER,
    created_at REAL NOT NULL,
    updated_at REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS tickets_fp ON tickets(project, fingerprint);

CREATE TABLE IF NOT EXISTS ticket_events (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id INTEGER NOT NULL,
    ts REAL NOT NULL,
    kind TEXT NOT NULL,
    text TEXT NOT NULL,
    data TEXT
);
CREATE INDEX IF NOT EXISTS ticket_events_t ON ticket_events(ticket_id);

CREATE TABLE IF NOT EXISTS threads (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ticket_id INTEGER NOT NULL UNIQUE,
    project TEXT NOT NULL,
    title TEXT NOT NULL,
    kind TEXT NOT NULL,
    unread INTEGER NOT NULL DEFAULT 1,
    archived INTEGER NOT NULL DEFAULT 0,
    session_id TEXT,
    session_provider TEXT,
    busy INTEGER NOT NULL DEFAULT 0,
    updated_at REAL NOT NULL
);

CREATE TABLE IF NOT EXISTS thread_entries (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    thread_id INTEGER NOT NULL,
    ts REAL NOT NULL,
    role TEXT NOT NULL,
    kind TEXT NOT NULL,
    title TEXT,
    body TEXT NOT NULL,
    data TEXT
);
CREATE INDEX IF NOT EXISTS thread_entries_t ON thread_entries(thread_id);

CREATE TABLE IF NOT EXISTS counters (
    key TEXT PRIMARY KEY,
    value REAL NOT NULL DEFAULT 0
);
"""

# Board columns, in order. ``status`` values map onto them in the UI. ``grouping`` is a new
# ticket waiting for the judge to say whether it duplicates an open one; ``merged`` is one
# that did (``duplicate_of`` names the ticket it was folded into). ``no_fix`` is one the fixer
# looked into and decided a code change is not the answer (an outage, a quota): open until
# someone acknowledges it, because the error itself has not gone away.
STATUSES = ("grouping", "new", "queued", "priming", "fixing", "review", "needs_human", "no_fix", "done", "ignored", "merged")
OPEN_STATUSES = ("grouping", "new", "queued", "priming", "fixing", "review", "needs_human", "no_fix")


class Store:
    def __init__(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            self._conn.executescript(SCHEMA)
            have = {r["name"] for r in self._conn.execute("PRAGMA table_info(tickets)").fetchall()}
            for col, decl in (("group_key", "TEXT"), ("signature", "TEXT"), ("duplicate_of", "INTEGER")):
                if col not in have:
                    self._conn.execute(f"ALTER TABLE tickets ADD COLUMN {col} {decl}")
            self._conn.execute("CREATE INDEX IF NOT EXISTS tickets_group ON tickets(project, group_key)")
            # A restart interrupts any fix in flight: put those back in the queue.
            self._conn.execute("UPDATE tickets SET status='queued' WHERE status IN ('priming','fixing')")
            self._conn.execute("UPDATE threads SET busy=0")
        self._log_inserts = 0

    # -- helpers ---------------------------------------------------------------

    def _q(self, sql: str, args: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, args).fetchall()]

    def _x(self, sql: str, args: tuple[Any, ...] = ()) -> int:
        with self._lock:
            cur = self._conn.execute(sql, args)
            return cur.lastrowid or 0

    # -- logs ------------------------------------------------------------------

    def add_log(self, ts: float, project: str, source: str, level: str | None, text: str, fp: str) -> int:
        lid = self._x(
            "INSERT INTO logs(ts, project, source, level, text, fingerprint, verdict) VALUES (?,?,?,?,?,?,'pending')",
            (ts, project, source, level, text, fp),
        )
        self._log_inserts += 1
        if self._log_inserts % 1000 == 0:
            self._x("DELETE FROM logs WHERE id <= ?", (lid - LOG_RETENTION,))
        return lid

    def set_log_verdicts(self, ids: list[int], verdict: str, tier: str, confidence: float) -> None:
        if not ids:
            return
        with self._lock:
            self._conn.executemany(
                "UPDATE logs SET verdict=?, tier=?, confidence=? WHERE id=?",
                [(verdict, tier, confidence, i) for i in ids],
            )

    def recent_logs(self, limit: int = 300, project: str | None = None) -> list[dict[str, Any]]:
        if project:
            rows = self._q("SELECT * FROM logs WHERE project=? ORDER BY id DESC LIMIT ?", (project, limit))
        else:
            rows = self._q("SELECT * FROM logs ORDER BY id DESC LIMIT ?", (limit,))
        return rows[::-1]

    def logs_for_fingerprint(self, project: str, fp: str, limit: int = 5) -> list[dict[str, Any]]:
        return self._q(
            "SELECT * FROM logs WHERE project=? AND fingerprint=? ORDER BY id DESC LIMIT ?", (project, fp, limit)
        )

    # -- fingerprints ------------------------------------------------------------

    def get_fp(self, project: str, fp: str) -> dict[str, Any] | None:
        rows = self._q("SELECT * FROM fingerprints WHERE project=? AND fp=?", (project, fp))
        return rows[0] if rows else None

    def touch_fp(self, project: str, fp: str, template: str, sample: str, ts: float) -> dict[str, Any]:
        with self._lock:
            self._conn.execute(
                """INSERT INTO fingerprints(project, fp, template, sample, count, first_seen, last_seen)
                   VALUES (?,?,?,?,1,?,?)
                   ON CONFLICT(project, fp) DO UPDATE SET count=count+1, last_seen=excluded.last_seen""",
                (project, fp, template, sample, ts, ts),
            )
            return self.get_fp(project, fp) or {}

    def set_fp_verdict(self, project: str, fp: str, *, verdict: str, kind: str | None, title: str | None,
                       reason: str | None, tier: str, confidence: float, human: bool = False) -> None:
        self._x(
            """UPDATE fingerprints SET verdict=?, kind=?, title=COALESCE(?, title), reason=COALESCE(?, reason),
               tier=?, confidence=?, human=MAX(human, ?) WHERE project=? AND fp=?""",
            (verdict, kind, title, reason, tier, confidence, int(human), project, fp),
        )

    def set_fp_ticket(self, project: str, fp: str, ticket_id: int) -> None:
        self._x("UPDATE fingerprints SET ticket_id=? WHERE project=? AND fp=?", (ticket_id, project, fp))

    def recent_fps(self, limit: int = 100) -> list[dict[str, Any]]:
        return self._q("SELECT * FROM fingerprints ORDER BY last_seen DESC LIMIT ?", (limit,))

    # -- tickets -------------------------------------------------------------------

    def create_ticket(self, **f: Any) -> int:
        now = time.time()
        f.setdefault("created_at", now)
        f.setdefault("updated_at", now)
        cols = ", ".join(f)
        marks = ", ".join("?" for _ in f)
        return self._x(f"INSERT INTO tickets({cols}) VALUES ({marks})", tuple(f.values()))

    def update_ticket(self, ticket_id: int, **f: Any) -> None:
        f["updated_at"] = time.time()
        sets = ", ".join(f"{k}=?" for k in f)
        self._x(f"UPDATE tickets SET {sets} WHERE id=?", (*f.values(), ticket_id))

    def bump_ticket(self, ticket_id: int, ts: float) -> None:
        self._x("UPDATE tickets SET occurrences=occurrences+1, last_seen=? WHERE id=?", (ts, ticket_id))

    def ticket(self, ticket_id: int) -> dict[str, Any] | None:
        rows = self._q("SELECT * FROM tickets WHERE id=?", (ticket_id,))
        return _ticket_out(rows[0]) if rows else None

    def tickets(self) -> list[dict[str, Any]]:
        return [_ticket_out(r) for r in self._q("SELECT * FROM tickets ORDER BY id DESC LIMIT 500")]

    def ticket_for_fp(self, project: str, fp: str) -> dict[str, Any] | None:
        rows = self._q("SELECT * FROM tickets WHERE project=? AND fingerprint=? ORDER BY id DESC LIMIT 1", (project, fp))
        return _ticket_out(rows[0]) if rows else None

    def ticket_for_group(self, project: str, key: str) -> dict[str, Any] | None:
        """The newest ticket of a group; a merged one stands for the ticket it was merged into."""
        rows = self._q("SELECT * FROM tickets WHERE project=? AND group_key=? ORDER BY id DESC LIMIT 1", (project, key))
        t = _ticket_out(rows[0]) if rows else None
        seen: set[int] = set()
        while t and t["status"] == "merged" and t.get("duplicate_of") and t["id"] not in seen:
            seen.add(t["id"])
            t = self.ticket(t["duplicate_of"])
        return t

    def move_fingerprints(self, from_ticket: int, to_ticket: int) -> None:
        self._x("UPDATE fingerprints SET ticket_id=? WHERE ticket_id=?", (to_ticket, from_ticket))

    def tickets_with_status(self, *statuses: str) -> list[dict[str, Any]]:
        marks = ",".join("?" for _ in statuses)
        return [_ticket_out(r) for r in self._q(f"SELECT * FROM tickets WHERE status IN ({marks}) ORDER BY id", statuses)]

    def add_ticket_event(self, ticket_id: int, kind: str, text: str, data: Any = None) -> dict[str, Any]:
        ts = time.time()
        eid = self._x(
            "INSERT INTO ticket_events(ticket_id, ts, kind, text, data) VALUES (?,?,?,?,?)",
            (ticket_id, ts, kind, text, json.dumps(data) if data is not None else None),
        )
        return {"id": eid, "ticket_id": ticket_id, "ts": ts, "kind": kind, "text": text, "data": data}

    def ticket_events(self, ticket_id: int) -> list[dict[str, Any]]:
        rows = self._q("SELECT * FROM ticket_events WHERE ticket_id=? ORDER BY id", (ticket_id,))
        for r in rows:
            r["data"] = json.loads(r["data"]) if r["data"] else None
        return rows

    # -- inbox: one thread per ticket ----------------------------------------------------

    def ensure_thread(self, ticket_id: int, project: str, title: str, kind: str) -> int:
        with self._lock:
            row = self._conn.execute("SELECT id FROM threads WHERE ticket_id=?", (ticket_id,)).fetchone()
            if row:
                return int(row["id"])
            return self._x(
                "INSERT INTO threads(ticket_id, project, title, kind, updated_at) VALUES (?,?,?,?,?)",
                (ticket_id, project, title, kind, time.time()),
            )

    def add_entry(self, thread_id: int, role: str, kind: str, body: str, *, title: str | None = None,
                  data: Any = None, notify: bool = True) -> dict[str, Any]:
        ts = time.time()
        eid = self._x(
            "INSERT INTO thread_entries(thread_id, ts, role, kind, title, body, data) VALUES (?,?,?,?,?,?,?)",
            (thread_id, ts, role, kind, title, body, json.dumps(data) if data is not None else None),
        )
        if role == "system":
            # A notification surfaces the thread again, even if it was archived.
            self._x("UPDATE threads SET kind=?, updated_at=?, unread=MAX(unread, ?), archived=CASE WHEN ? THEN 0 ELSE archived END "
                    "WHERE id=?", (kind, ts, int(notify), int(notify), thread_id))
        else:
            self._x("UPDATE threads SET updated_at=? WHERE id=?", (ts, thread_id))
        return {"id": eid, "thread_id": thread_id, "ts": ts, "role": role, "kind": kind, "title": title,
                "body": body, "data": data}

    def update_thread(self, thread_id: int, **f: Any) -> None:
        sets = ", ".join(f"{k}=?" for k in f)
        self._x(f"UPDATE threads SET {sets} WHERE id=?", (*f.values(), thread_id))

    def thread(self, thread_id: int) -> dict[str, Any] | None:
        rows = self._q(
            "SELECT th.*, t.status AS ticket_status, t.pr_url, t.branch FROM threads th "
            "JOIN tickets t ON t.id = th.ticket_id WHERE th.id=?", (thread_id,))
        return rows[0] if rows else None

    def thread_for_ticket(self, ticket_id: int) -> dict[str, Any] | None:
        rows = self._q("SELECT id FROM threads WHERE ticket_id=?", (ticket_id,))
        return self.thread(rows[0]["id"]) if rows else None

    def threads(self, archived: bool = False, limit: int = 300) -> list[dict[str, Any]]:
        return self._q(
            "SELECT th.*, t.status AS ticket_status, t.pr_url, t.occurrences, "
            " (SELECT title FROM thread_entries e WHERE e.thread_id = th.id AND e.role='system' ORDER BY e.id DESC LIMIT 1) AS headline, "
            " (SELECT body FROM thread_entries e WHERE e.thread_id = th.id ORDER BY e.id DESC LIMIT 1) AS last_body "
            "FROM threads th JOIN tickets t ON t.id = th.ticket_id WHERE th.archived=? ORDER BY th.updated_at DESC LIMIT ?",
            (int(archived), limit))

    def entries(self, thread_id: int) -> list[dict[str, Any]]:
        rows = self._q("SELECT * FROM thread_entries WHERE thread_id=? ORDER BY id", (thread_id,))
        for r in rows:
            r["data"] = json.loads(r["data"]) if r["data"] else None
        return rows

    def unread_count(self) -> int:
        rows = self._q("SELECT COUNT(*) AS n FROM threads WHERE unread=1 AND archived=0")
        return int(rows[0]["n"]) if rows else 0

    # -- counters --------------------------------------------------------------------

    def incr(self, key: str, by: float = 1) -> None:
        self._x(
            "INSERT INTO counters(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=value+excluded.value",
            (key, by),
        )

    def counters(self) -> dict[str, float]:
        return {r["key"]: r["value"] for r in self._q("SELECT key, value FROM counters")}


def _ticket_out(row: dict[str, Any]) -> dict[str, Any]:
    for col in ("result", "signature"):
        if row.get(col):
            try:
                row[col] = json.loads(row[col])
            except (TypeError, json.JSONDecodeError):
                pass
    return row
