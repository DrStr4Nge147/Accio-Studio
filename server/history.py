"""Server-side job history (SQLite). Shared across devices; every seed and parameter is kept so a job can be reused."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS jobs (
    id          TEXT PRIMARY KEY,
    created_at  REAL NOT NULL,
    finished_at REAL,
    mode        TEXT NOT NULL,
    label       TEXT NOT NULL,
    template    TEXT NOT NULL,
    status      TEXT NOT NULL,
    params      TEXT NOT NULL,
    seeds       TEXT NOT NULL,
    prompt_id   TEXT,
    outputs     TEXT NOT NULL DEFAULT '[]',
    prompt_used TEXT,
    error       TEXT,
    warnings    TEXT NOT NULL DEFAULT '[]'
);
CREATE INDEX IF NOT EXISTS jobs_created ON jobs (created_at DESC);
CREATE INDEX IF NOT EXISTS jobs_prompt ON jobs (prompt_id);
"""
JSON_COLS = ("params", "seeds", "outputs", "warnings")
ACTIVE = ("queued", "running")


class History:
    def __init__(self, path: Path):
        path.parent.mkdir(parents=True, exist_ok=True)
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.Lock()
        with self._lock:
            self._db.executescript(SCHEMA)
            # Added later: a character sheet's per-view renders point at their sheet and stay out of the gallery.
            if "parent" not in {r["name"] for r in self._db.execute("PRAGMA table_info(jobs)")}:
                self._db.execute("ALTER TABLE jobs ADD COLUMN parent TEXT")
            self._db.execute("CREATE INDEX IF NOT EXISTS jobs_parent ON jobs (parent)")
            self._db.commit()

    @staticmethod
    def _row(r: sqlite3.Row | None) -> dict[str, Any] | None:
        if r is None:
            return None
        d = dict(r)
        for c in JSON_COLS:
            d[c] = json.loads(d[c])
        return d

    def create(self, job: dict[str, Any]) -> None:
        with self._lock:
            self._db.execute(
                "INSERT INTO jobs (id, created_at, mode, label, template, status, params, seeds, prompt_id, warnings, parent)"
                " VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    job["id"], job["created_at"], job["mode"], job["label"], job["template"], job["status"],
                    json.dumps(job["params"]), json.dumps(job["seeds"]), job.get("prompt_id"), json.dumps(job.get("warnings", [])),
                    job.get("parent"),
                ),
            )
            self._db.commit()

    def update(self, job_id: str, **fields: Any) -> None:
        if not fields:
            return
        for c in JSON_COLS:
            if c in fields:
                fields[c] = json.dumps(fields[c])
        cols = ", ".join(f"{k} = ?" for k in fields)
        with self._lock:
            self._db.execute(f"UPDATE jobs SET {cols} WHERE id = ?", (*fields.values(), job_id))  # keys are code-controlled
            self._db.commit()

    def get(self, job_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._row(self._db.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone())

    def by_prompt_id(self, prompt_id: str) -> dict[str, Any] | None:
        with self._lock:
            return self._row(self._db.execute("SELECT * FROM jobs WHERE prompt_id = ?", (prompt_id,)).fetchone())

    def list(
        self, limit: int = 30, before: float | None = None, status: str | None = None, group: str | None = None
    ) -> list[dict[str, Any]]:
        """Newest first. `group` is "create" or "edit" (everything that is not create). Per-view renders of a sheet are not listed,
        and neither are XY plots (see list_mode): the gallery does not know that mode."""
        where, args = ["parent IS NULL", "mode != 'xyplot'"], []
        if before is not None:
            where.append("created_at < ?")
            args.append(before)
        if status is not None:
            where.append("status = ?")
            args.append(status)
        if group == "create":
            where.append("mode = 'create'")
        elif group == "edit":
            where.append("mode != 'create'")
        q = "SELECT * FROM jobs" + (" WHERE " + " AND ".join(where) if where else "")
        q += " ORDER BY created_at DESC LIMIT ?"
        args.append(limit)
        with self._lock:
            return [self._row(r) for r in self._db.execute(q, args).fetchall()]

    def list_mode(self, mode: str, limit: int) -> list[dict[str, Any]]:
        """Newest first: top-level jobs of one mode (the modes `list` leaves out)."""
        with self._lock:
            rows = self._db.execute(
                "SELECT * FROM jobs WHERE parent IS NULL AND mode = ? ORDER BY created_at DESC LIMIT ?", (mode, limit)
            ).fetchall()
        return [self._row(r) for r in rows]

    def delete(self, job_id: str) -> bool:
        """Remove a finished job's record. The image file stays in the backend's output folder."""
        with self._lock:
            cur = self._db.execute("DELETE FROM jobs WHERE id = ? AND status NOT IN ('queued', 'running')", (job_id,))
            self._db.commit()
            return cur.rowcount > 0

    def children(self, parent: str) -> list[dict[str, Any]]:
        with self._lock:
            return [self._row(r) for r in self._db.execute("SELECT * FROM jobs WHERE parent = ? ORDER BY created_at, rowid", (parent,)).fetchall()]

    def delete_children(self, parent: str) -> None:
        with self._lock:
            self._db.execute("DELETE FROM jobs WHERE parent = ? AND status NOT IN ('queued', 'running')", (parent,))
            self._db.commit()

    def active(self) -> list[dict[str, Any]]:
        with self._lock:
            rows = self._db.execute(
                f"SELECT * FROM jobs WHERE status IN ({','.join('?' * len(ACTIVE))}) ORDER BY created_at", ACTIVE
            ).fetchall()
        return [self._row(r) for r in rows]

    def finish(self, job_id: str, status: str, **fields: Any) -> None:
        self.update(job_id, status=status, finished_at=time.time(), **fields)
