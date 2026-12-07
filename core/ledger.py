"""SQLite-леджер (план §4): идемпотентность + audit + runs.

Ключевое правило — mark-after-effect: done() метится ТОЛЬКО после подтверждённого
эффекта (не в dry-run). Это делает Runner, а не агент.
"""

from __future__ import annotations

import os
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
CREATE TABLE IF NOT EXISTS work (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    kind     TEXT NOT NULL,
    key      TEXT NOT NULL,
    payload  TEXT,
    status   TEXT NOT NULL,
    attempts INTEGER NOT NULL DEFAULT 0,
    created  REAL,
    updated  REAL,
    detail   TEXT,
    owner    INTEGER,
    not_before REAL,
    UNIQUE (kind, key)
);
CREATE TABLE IF NOT EXISTS events (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    at       REAL,
    source   TEXT,
    unit     TEXT,
    kind     TEXT NOT NULL,
    key      TEXT NOT NULL UNIQUE,
    payload  TEXT,
    handled  REAL,
    detail   TEXT
);
"""
WORK_STATUSES = ("queued", "running", "done", "failed", "interrupted")


def _alive_orc(pid) -> bool:
    """Живой процесс оркестратора (не этот): строка очереди, взятая им, — его работа."""
    try:
        pid = int(pid or 0)
    except (TypeError, ValueError):
        return False
    if pid <= 0 or pid == os.getpid():
        return False
    try:
        with open(f"/proc/{pid}/cmdline", "rb") as f:
            return b"orchestrator" in f.read()
    except OSError:
        return False


class Ledger:
    def __init__(self, path: str = ":memory:", clock=time.time):
        self.path = path
        self._clock = clock
        # один коннект на все потоки джоб (":memory:" иначе у каждого потока своя пустая база) —
        # под замком: транзакция `with self._db` одного потока не должна коммитить/ловить чужую
        # timeout=30 и WAL (аудит 28.11): демон и ручной cli пишут в один файл — при 5 с по умолчанию и журнале без WAL
        # длинная запись одного давала «database is locked» другому, прогон оставался running
        self._db = sqlite3.connect(path, timeout=30, check_same_thread=False)
        self._db.row_factory = sqlite3.Row
        self._lock = threading.RLock()
        if path != ":memory:":
            self._db.execute("PRAGMA journal_mode=WAL")
        with self._lock, self._db:
            self._db.executescript(_SCHEMA)
            cols = {r[1] for r in self._db.execute("PRAGMA table_info(work)")}
            if "owner" not in cols:
                self._db.execute("ALTER TABLE work ADD COLUMN owner INTEGER")  # база до 28.11
            if "not_before" not in cols:
                self._db.execute("ALTER TABLE work ADD COLUMN not_before REAL")  # база до 07.12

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
    def audit(self, action: str, target: str = "", status: str = "ok", detail: str = "", run_id: str = "-"):
        self._w(
            "INSERT INTO audit(at, run_id, action, target, status, detail) " "VALUES (?,?,?,?,?,?)",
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

    # --- очередь work (agents/inbox/queue.py) ----------------------------
    def work_enqueue(self, kind: str, key: str, payload: str = "") -> int | None:
        """В очередь (queued). (kind, key) уже был — None: повторно не ставим."""
        with self._lock, self._db:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO work(kind, key, payload, status, created, updated) "
                "VALUES (?,?,?,'queued',?,?)",
                (kind, key, payload, self._clock(), self._clock()),
            )
            return cur.lastrowid if cur.rowcount else None

    def work_claim(self, limit: int = 1, kind: str = "", skip: str = "") -> list[dict]:
        """Взять до limit задач queued (старые первыми; отложенные — когда подошёл срок) → running, attempts+1.
        kind — только этот вид, skip — кроме этого (посадка отложенного шага — своя джоба land)."""
        where, args = "status='queued' AND (not_before IS NULL OR not_before <= ?)", [self._clock()]
        if kind:
            where, args = where + " AND kind=?", [*args, kind]
        if skip:
            where, args = where + " AND kind!=?", [*args, skip]
        with self._lock, self._db:
            rows = [
                dict(r)
                for r in self._db.execute(
                    f"SELECT * FROM work WHERE {where} ORDER BY id LIMIT ?", (*args, int(limit))
                ).fetchall()
            ]
            for r in rows:
                self._db.execute(
                    "UPDATE work SET status='running', attempts=attempts+1, updated=?, owner=? WHERE id=?",
                    (self._clock(), os.getpid(), r["id"]),
                )
                r["status"], r["attempts"] = "running", r["attempts"] + 1
        return rows

    def work_finish(self, wid: int, status: str, detail: str = "") -> None:
        assert status in WORK_STATUSES, status
        self._w("UPDATE work SET status=?, detail=?, updated=? WHERE id=?", (status, detail, self._clock(), wid))

    def work_defer(self, wid: int, seconds: float, detail: str = "") -> None:
        """Назад в queued не раньше чем через seconds; попытка не сгорает."""
        now = self._clock()
        self._w(
            "UPDATE work SET status='queued', attempts=MAX(attempts-1, 0), not_before=?, detail=?, updated=? "
            "WHERE id=?",
            (now + seconds, detail, now, wid),
        )

    def work_requeue(self, max_attempts: int = 3) -> int:
        """Старт демона: running прошлого процесса — interrupted, interrupted — снова queued. → сколько.
        Аудит 28.11: строку, которую сейчас выполняет живой процесс оркестратора (ручной cli в том же контейнере),
        не трогаем — иначе задача шла дважды; прерванное max_attempts раз — failed, а не снова в очередь: задание,
        которое роняет сам демон (OOM), иначе роняло его по кругу (restart: always)."""
        now = self._clock()
        with self._lock, self._db:
            for r in self._db.execute("SELECT id, owner FROM work WHERE status='running'").fetchall():
                if not _alive_orc(r["owner"]):
                    self._db.execute("UPDATE work SET status='interrupted', updated=? WHERE id=?", (now, r["id"]))
            self._db.execute(
                "UPDATE work SET status='failed', updated=?, detail=? WHERE status='interrupted' AND attempts >= ?",
                (
                    now,
                    f"прервано {max_attempts} раз (демон падал или перезапускался на этой задаче) — не повторяю",
                    int(max_attempts),
                ),
            )
            cur = self._db.execute("UPDATE work SET status='queued', updated=? WHERE status='interrupted'", (now,))
            return cur.rowcount

    def work_items(self, status: str | None = None, limit: int = 50) -> list[dict]:
        if status:
            rows = self._q("SELECT * FROM work WHERE status=? ORDER BY id LIMIT ?", (status, limit))
        else:
            rows = self._q("SELECT * FROM work ORDER BY id DESC LIMIT ?", (limit,))
        return [dict(r) for r in rows]

    # --- события по работе (core/events) ---------------------------------
    def event_add(self, source: str, unit: str, kind: str, key: str, payload: str = "") -> int | None:
        """Событие (дедуп по key — то же событие второй раз не встаёт). → id или None (уже было)."""
        with self._lock, self._db:
            cur = self._db.execute(
                "INSERT OR IGNORE INTO events(at, source, unit, kind, key, payload) VALUES (?,?,?,?,?,?)",
                (self._clock(), source, unit, kind, key, payload),
            )
            return cur.lastrowid if cur.rowcount else None

    def events_pending(self, limit: int = 50) -> list[dict]:
        return [dict(r) for r in self._q("SELECT * FROM events WHERE handled IS NULL ORDER BY id LIMIT ?", (limit,))]

    def event_done(self, eid: int, detail: str = "") -> None:
        self._w("UPDATE events SET handled=?, detail=? WHERE id=?", (self._clock(), detail[:500], eid))

    def events_for(self, unit: str, limit: int = 20) -> list[dict]:
        return [dict(r) for r in self._q("SELECT * FROM events WHERE unit=? ORDER BY id DESC LIMIT ?", (unit, limit))]

    # --- scratch state ---------------------------------------------------
    def set_state(self, key: str, val: str):
        self._w(
            "INSERT OR REPLACE INTO state(key, val, at) VALUES (?,?,?)",
            (key, val, self._clock()),
        )

    def del_state(self, key: str):
        self._w("DELETE FROM state WHERE key=?", (key,))

    def states(self, prefix: str) -> dict[str, str]:
        """Все ключи state с префиксом → {key: val} (очереди ожиданий: task.<KEY>.wait)."""
        rows = self._q(
            "SELECT key, val FROM state WHERE key LIKE ? ESCAPE '\\'",
            (prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%",),
        )
        return {r["key"]: r["val"] for r in rows}

    def get_state(self, key: str, default=None):
        rows = self._q("SELECT val FROM state WHERE key=?", (key,))
        return rows[0]["val"] if rows else default

    def get_json(self, key: str, default=None):
        """JSON-значение ключа; нет, пусто или битое — default (27.11, ревью: 28 копий json.loads(get_state(…) or "{}"))."""
        import json

        raw = self.get_state(key, "") or ""
        try:
            return json.loads(raw) if raw else default
        except ValueError:
            return default

    def close(self):
        with self._lock, closing(self._db):
            pass
