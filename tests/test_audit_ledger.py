"""Аудит 28.11 №8/№9: очередь work при старте демона и SQLite под двумя процессами."""

import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest

from orchestrator.core.ledger import Ledger


class TestRequeue(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))

    def _running(self, key, attempts, owner):
        self.led._w(
            "INSERT INTO work (kind, key, status, attempts, owner) VALUES ('task.run', ?, 'running', ?, ?)",
            (key, attempts, owner),
        )

    def test_attempts_cap_and_live_owner(self):
        live = subprocess.Popen([sys.executable, "-c", "import time; time.sleep(5)  # orchestrator cli"])
        try:
            self._running("a", 1, 999999)  # прошлый процесс, первая попытка → снова в очередь
            self._running("b", 3, 999998)  # прерывалось уже 3 раза → failed
            self._running("c", 1, live.pid)  # живой процесс оркестратора (ручной cli) → не трогаем
            self.assertEqual(self.led.work_requeue(3), 1)
        finally:
            live.kill()
        st = {r["key"]: r["status"] for r in self.led.work_items()}
        self.assertEqual(st, {"a": "queued", "b": "failed", "c": "running"})

    def test_claim_records_owner(self):
        self.led._w("INSERT INTO work (kind, key, status) VALUES ('task.run', 'x', 'queued')")
        self.assertEqual(self.led.work_claim(1)[0]["key"], "x")
        self.assertEqual(self.led.work_items("running")[0]["owner"], os.getpid())


class TestSqlite(unittest.TestCase):
    def test_wal_and_old_db_gets_owner_column(self):
        path = os.path.join(tempfile.mkdtemp(), "old.sqlite3")
        db = sqlite3.connect(path)
        db.execute(
            "CREATE TABLE work (id INTEGER PRIMARY KEY AUTOINCREMENT, kind TEXT NOT NULL, key TEXT NOT NULL, "
            "payload TEXT, status TEXT NOT NULL, attempts INTEGER NOT NULL DEFAULT 0, created REAL, "
            "updated REAL, detail TEXT, UNIQUE (kind, key))"
        )
        db.commit()
        db.close()
        led = Ledger(path)
        self.assertEqual(led._q("PRAGMA journal_mode")[0][0], "wal")
        self.assertIn("owner", {r[1] for r in led._q("PRAGMA table_info(work)")})


if __name__ == "__main__":
    unittest.main()
