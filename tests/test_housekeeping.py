"""housekeeping: служебные ключи ledger и пустые — уходят по сроку; ключи задач и дедуп — остаются (27.11, ревью)."""

import os
import tempfile
import time
import unittest
from types import SimpleNamespace

from orchestrator.agents.infra import housekeeping as H
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings


class TestLedgerCleanup(unittest.TestCase):
    def test_old_service_and_empty_keys_go_task_keys_stay(self):
        led = Ledger(os.path.join(tempfile.mkdtemp(), "l.sqlite3"))
        now = time.time()
        for key, val in (
            ("chat.attempts.p1", "2"),
            ("fc.verdict.g/x!1#a#1", "{}"),
            ("mm.follow.r1", ""),
            ("opencode.session.ADAS-1", "ses_x"),
            ("chat.attempts.fresh", "1"),
        ):
            led.set_state(key, val)
        led.mark("chat", "old-post")
        old = now - 40 * 86400
        led._w("UPDATE state SET at=? WHERE key != 'chat.attempts.fresh'", (old,))
        led._w("UPDATE done SET at=?", (old,))
        ctx = SimpleNamespace(ledger=led, settings=Settings({}), dry_run=False)
        out = H._ledger(ctx, now)
        self.assertEqual(out["state"], 3)
        self.assertEqual(led.get_state("opencode.session.ADAS-1", ""), "ses_x")
        self.assertEqual(led.get_state("chat.attempts.fresh", ""), "1")
        self.assertEqual(led.get_state("chat.attempts.p1", ""), "")
        self.assertTrue(led.done("chat", "old-post"))  # дедуп не трогаем


if __name__ == "__main__":
    unittest.main()
