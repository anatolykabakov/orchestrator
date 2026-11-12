"""SQLite-леджер (план §4): идемпотентность + audit + runs.

Ключевое правило — mark-after-effect: done() метится ТОЛЬКО после подтверждённого
эффекта (не в dry-run). Это делает Runner, а не агент.
"""

from __future__ import annotations

import sqlite3
import threading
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
        # один коннект на все потоки джоб (":memory:" иначе у каждого потока своя пустая база) —
        # под замком: транзакция `with self._db` одного потока не должна коммитить/ловить чужую
        self._db = sqlite3.connect(path, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        with self._lock, self._db:
            self._db.executescript(_SCHEMA)

    def _q(self, sql: str, args=()) -> list:
        """Чтение под замком: строки выбираются целиком, курсор наружу не уходит."""
        with self._lock:
            return self._db.execute(sql, args).fetchall()

    def _w(self, sql: str, args=()) -> None:
        with self._lock, self._db:
            self._db.execute(sql, args)

    # --- идемпотентность -------------------------------------------------
    def done(self, kind: str, key: str) -> bool:
        return bool(self._q("SELECT 1 FROM done WHERE kind=? AND key=?", (kind, key)))

    def mark(self, kind: str, key: str):
        self._w(
            "INSERT OR REPLACE INTO done(kind, key, at) VALUES (?,?,?)",
            (kind, key, self._clock()),
        )

    def age(self, kind: str, key: str):
        """Секунды с момента метки, или None если метки нет."""
        rows = self._q("SELECT ? - at FROM done WHERE kind=? AND key=?", (self._clock(), kind, key))
        return rows[0][0] if rows else None

    # --- audit -----------------------------------------------------------
    def audit(
        self, action: str, target: str = "", status: str = "ok", detail: str = "", run_id: str = "-"
    ):
        self._w(
            "INSERT INTO audit(at, run_id, action, target, status, detail) "
            "VALUES (?,?,?,?,?,?)",
            (self._clock(), run_id, action, target, status, detail),
        )

    def recent_audit(self, limit: int = 20) -> list[dict]:
        return [dict(r) for r in self._q("SELECT * FROM audit ORDER BY at DESC LIMIT ?", (limit,))]

    def audit_for_run(self, run_id: str) -> list[dict]:
        """Весь audit одного прогона в хронологии (для --verbose: диалог модели по run_id)."""
        return [dict(r) for r in self._q("SELECT * FROM audit WHERE run_id=? ORDER BY at", (run_id,))]

    # --- runs ------------------------------------------------------------
    def start_run(self, run_id: str, job: str, pipeline: str, trigger: str, dry_run: bool):
        self._w(
            "INSERT OR REPLACE INTO runs"
            "(run_id, job, pipeline, trigger, started, status, dry_run) "
            "VALUES (?,?,?,?,?,?,?)",
            (run_id, job, pipeline, trigger, self._clock(), "running", int(dry_run)),
        )

    def finish_run(self, run_id: str, status: str, detail: str = ""):
        self._w(
            "UPDATE runs SET finished=?, status=?, detail=? WHERE run_id=?",
            (self._clock(), status, detail, run_id),
        )

    def close_interrupted(self, detail: str = "оборван перезапуском демона") -> int:
        """Прогоны в `running` от прошлого процесса демона — `interrupted`. Зовётся на старте демона: процесс
        убит (docker stop по таймауту, kill) — finish_run не вызвался, запись висела бы `running` навсегда."""
        n = len(self._q("SELECT run_id FROM runs WHERE status='running'"))
        if n:
            self._w(
                "UPDATE runs SET finished=?, status='interrupted', detail=? WHERE status='running'",
                (self._clock(), detail),
            )
        return n

    def recent_runs(self, limit: int = 20) -> list[dict]:
        return [dict(r) for r in self._q("SELECT * FROM runs ORDER BY started DESC LIMIT ?", (limit,))]

    # --- scratch state ---------------------------------------------------
    def set_state(self, key: str, val: str):
        self._w(
            "INSERT OR REPLACE INTO state(key, val, at) VALUES (?,?,?)",
            (key, val, self._clock()),
        )

    def get_state(self, key: str, default=None):
        rows = self._q("SELECT val FROM state WHERE key=?", (key,))
        return rows[0]["val"] if rows else default

    def close(self):
        with self._lock, closing(self._db):
            pass
