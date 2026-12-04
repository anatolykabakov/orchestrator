"""ctx.effect — шлюз внешнего действия (архитектура a): done → пропуск, dry → лог, live → вызов → mark → audit."""

import os
import tempfile
import unittest

from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings


class TestEffect(unittest.TestCase):
    def setUp(self):
        self.led = Ledger(os.path.join(tempfile.mkdtemp(), "ledger.sqlite3"))

    def _ctx(self, dry):
        return Context(Settings({}), None, self.led, Logger(quiet=True), dry_run=dry, run_id="r1")

    def _audit(self):
        return [
            (r["action"], r["target"], r["status"], r["detail"]) for r in self.led._q("SELECT * FROM audit ORDER BY at")
        ]

    def test_dry_does_nothing(self):
        calls = []
        self.assertIsNone(
            self._ctx(True).effect(
                "close jira", "ADAS-1", lambda: calls.append(1), audit="jira.close", mark=("jira_close", "ADAS-1")
            )
        )
        self.assertEqual((calls, self._audit(), self.led.done("jira_close", "ADAS-1")), ([], [], False))

    def test_live_calls_marks_audits_then_skips(self):
        ctx, calls = self._ctx(False), []
        got = ctx.effect(
            "close jira",
            "ADAS-1",
            lambda: calls.append(1) or "Готово",
            audit="jira.close",
            mark=("jira_close", "ADAS-1"),
            detail=lambda r: f"→ {r}",
        )
        self.assertEqual(got, "Готово")
        self.assertTrue(self.led.done("jira_close", "ADAS-1"))
        self.assertEqual(self._audit(), [("jira.close", "ADAS-1", "ok", "→ Готово")])
        self.assertIsNone(ctx.effect("close jira", "ADAS-1", lambda: calls.append(2), mark=("jira_close", "ADAS-1")))
        self.assertEqual(calls, [1])  # второй раз — уже сделано

    def test_failure_audited_not_marked(self):
        ctx = self._ctx(False)

        def boom():
            raise RuntimeError("no transition")

        with self.assertRaises(RuntimeError):
            ctx.effect("close jira", "ADAS-2", boom, audit="jira.close", mark=("jira_close", "ADAS-2"))
        self.assertFalse(self.led.done("jira_close", "ADAS-2"))
        self.assertEqual(self._audit(), [("jira.close", "ADAS-2", "error", "RuntimeError: no transition")])


if __name__ == "__main__":
    unittest.main()
