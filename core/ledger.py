"""SQLite-леджер (план §4): идемпотентность + audit + runs.

Ключевое правило — mark-after-effect: done() метится ТОЛЬКО после подтверждённого
эффекта (не в dry-run). Это делает Runner, а не агент.
"""

from __future__ import annotations

import sqlite3
import time
from contextlib import closing

_SCHEMA = """
CREATE TABLE IF NOT EXISTS done (
    kind TEXT NOT NULL,
    key  TEXT NOT NULL,
    at   REAL NOT NULL,
    PRIMARY KEY (kind, key)
);
CREATE TABLE IF NOT EXISTS audit (
    at     REAL NOT NULL,
    run_id TEXT,
    action TEXT,
    target TEXT,
    status TEXT,
    detail TEXT
);
CREATE TABLE IF NOT EXISTS runs (
    run_id   TEXT PRIMARY KEY,
    job      TEXT,
    pipeline TEXT,
    trigger  TEXT,
    started  REAL,
    finished REAL,
    status   TEXT,
    dry_run  INTEGER,
    detail   TEXT
);
CREATE TABLE IF NOT EXISTS state (
    key TEXT PRIMARY KEY,
    val TEXT,
    at  REAL
);
"""


class Ledger:
    def __init__(self, path: str = ":memory:", clock=time.time):
        self.path = path
        self._clock = clock
        # один коннект; SQLite сериализует записи сам
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        with self._db:
            self._db.executescript(_SCHEMA)

    # --- идемпотентность -------------------------------------------------
    def done(self, kind: str, key: str) -> bool:
        cur = self._db.execute("SELECT 1 FROM done WHERE kind=? AND key=?", (kind, key))
        return cur.fetchone() is not None

    def mark(self, kind: str, key: str):
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO done(kind, key, at) VALUES (?,?,?)",
                (kind, key, self._clock()),
            )

    def age(self, kind: str, key: str):
        """Секунды с момента метки, или None если метки нет."""
        row = self._db.execute(
            "SELECT ? - at FROM done WHERE kind=? AND key=?", (self._clock(), kind, key)
        ).fetchone()
        return row[0] if row else None

    # --- audit -----------------------------------------------------------
    def audit(
        self, action: str, target: str = "", status: str = "ok", detail: str = "", run_id: str = "-"
    ):
        with self._db:
            self._db.execute(
                "INSERT INTO audit(at, run_id, action, target, status, detail) "
                "VALUES (?,?,?,?,?,?)",
                (self._clock(), run_id, action, target, status, detail),
            )

    def recent_audit(self, limit: int = 20) -> list[dict]:
        cur = self._db.execute("SELECT * FROM audit ORDER BY at DESC LIMIT ?", (limit,))
        return [dict(r) for r in cur.fetchall()]

    def audit_for_run(self, run_id: str) -> list[dict]:
        """Весь audit одного прогона в хронологии (для --verbose: диалог модели по run_id)."""
        cur = self._db.execute("SELECT * FROM audit WHERE run_id=? ORDER BY at", (run_id,))
        return [dict(r) for r in cur.fetchall()]

    # --- runs ------------------------------------------------------------
    def start_run(self, run_id: str, job: str, pipeline: str, trigger: str, dry_run: bool):
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO runs"
                "(run_id, job, pipeline, trigger, started, status, dry_run) "
                "VALUES (?,?,?,?,?,?,?)",
                (run_id, job, pipeline, trigger, self._clock(), "running", int(dry_run)),
            )

    def finish_run(self, run_id: str, status: str, detail: str = ""):
        with self._db:
            self._db.execute(
                "UPDATE runs SET finished=?, status=?, detail=? WHERE run_id=?",
                (self._clock(), status, detail, run_id),
            )

    def recent_runs(self, limit: int = 20) -> list[dict]:
        cur = self._db.execute("SELECT * FROM runs ORDER BY started DESC LIMIT ?", (limit,))
        return [dict(r) for r in cur.fetchall()]

    # --- scratch state ---------------------------------------------------
    def set_state(self, key: str, val: str):
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO state(key, val, at) VALUES (?,?,?)",
                (key, val, self._clock()),
            )

    def get_state(self, key: str, default=None):
        cur = self._db.execute("SELECT val FROM state WHERE key=?", (key,))
        row = cur.fetchone()
        return row["val"] if row else default

    def close(self):
        with closing(self._db):
            pass
