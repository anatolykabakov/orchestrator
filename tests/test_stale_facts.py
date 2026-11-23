"""22.11 (ревью сессий): устаревшие блоки в промпте и ложное «done» ревью задачи."""

import os
import tempfile
import unittest
from types import SimpleNamespace

from orchestrator.agents.care import task_review as TR
from orchestrator.agents.task import _stale_blocks
from orchestrator.core.ledger import Ledger


class StaleBlocks(unittest.TestCase):
    def test_older_passport_with_other_sha_becomes_reference(self):
        a = "вступление\n# Паспорт ноды raw_read — adcu @ 07bc01127\nстарое\n# Другое\nx"
        b = "# Паспорт ноды raw_read — adcu @ 81023d215\nновое"
        out = _stale_blocks([a, b])
        self.assertNotIn("старое", out[0])
        self.assertIn("устарел, новее ниже", out[0])
        self.assertIn("# Другое", out[0])
        self.assertEqual(out[1], b)


class Blockers(unittest.TestCase):
    def _ctx(self):
        d = tempfile.mkdtemp(prefix="tr_")
        return SimpleNamespace(ledger=Ledger(os.path.join(d, "l.sqlite3")))

    def test_red_ci_blocks_done(self):
        ctx = self._ctx()
        mine = [{"id": "g/p!5", "pipeline": {"status": "failed"}}, {"id": "g/q!6", "pipeline": {"status": "success"}}]
        self.assertEqual(TR._blockers(ctx, "ADAS-1", mine), ["CI p!5: failed"])

    def test_green_and_no_items_not_blocked(self):
        self.assertEqual(TR._blockers(self._ctx(), "ADAS-1", [{"id": "g/p!5", "pipeline": {"status": "success"}}]), [])


if __name__ == "__main__":
    unittest.main()


class BagTime(unittest.TestCase):
    def test_small_number_is_not_epoch(self):
        from orchestrator.services.bags import BagError, parse_time

        with self.assertRaises(BagError):
            parse_time("1670", "BAG_2026_09_03_10_27_23", 0)
        self.assertEqual(parse_time("+2", "BAG_2026_09_03_10_27_23", 1000), 3000)


class BackgroundIsReadOnly(unittest.TestCase):
    def test_write_task_not_queued(self):
        from unittest import mock

        from orchestrator.agents.inbox import mm as MM

        sent = []
        ctx = SimpleNamespace(dry_run=False)
        with mock.patch.object(MM, "_send", lambda c, m, t: sent.append(t)), \
                mock.patch.object(MM.core, "mark", lambda *a, **k: None), \
                mock.patch.object(MM.queue, "enqueue", side_effect=AssertionError("не должно в очередь")):
            r = MM._take_work(ctx, {"post_id": "p1"}, "Починить джобу node-health и перезапусти демон")
        self.assertEqual(r["refused"], "write")
        self.assertIn("в фон не беру", sent[0])

    def test_read_task_queued(self):
        from unittest import mock

        from orchestrator.agents.inbox import mm as MM

        ctx = SimpleNamespace(dry_run=False, ledger=SimpleNamespace(audit=lambda *a, **k: None), run_id="r")
        with mock.patch.object(MM, "_send", lambda *a: None), mock.patch.object(MM.core, "mark", lambda *a, **k: None), \
                mock.patch.object(MM.queue, "enqueue", return_value=7) as q:
            r = MM._take_work(ctx, {"post_id": "p2"}, "разбери беги наката за два дня")
        self.assertEqual(r["queued"], 7)
        q.assert_called_once()
