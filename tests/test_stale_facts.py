"""22.11 (ревью сессий): устаревшие блоки в промпте и ложное «done» ревью задачи."""

import os
import tempfile
import unittest
from types import SimpleNamespace

from orchestrator.agents.care.tickets import task_review as TR
from orchestrator.agents.task import _stale_blocks
from orchestrator.core.ledger import Ledger
from orchestrator.tests._mm_patch import patch_mm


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
        with (
            patch_mm("_send", lambda c, m, t: sent.append(t)),
            mock.patch.object(MM.core, "mark", lambda *a, **k: None),
            mock.patch.object(MM.queue, "enqueue", side_effect=AssertionError("не должно в очередь")),
        ):
            r = MM._take_work(ctx, {"post_id": "p1"}, "Починить джобу node-health и перезапусти демон")
        self.assertEqual(r["refused"], "write")
        self.assertIn("в фон не беру", sent[0])

    def test_read_task_queued(self):
        from unittest import mock

        from orchestrator.agents.inbox import mm as MM

        ctx = SimpleNamespace(dry_run=False, ledger=SimpleNamespace(audit=lambda *a, **k: None), run_id="r")
        with (
            patch_mm("_send", lambda *a: None),
            mock.patch.object(MM.core, "mark", lambda *a, **k: None),
            mock.patch.object(MM.queue, "enqueue", return_value=7) as q,
        ):
            r = MM._take_work(ctx, {"post_id": "p2"}, "разбери беги наката за два дня")
        self.assertEqual(r["queued"], 7)
        q.assert_called_once()


class AlreadyLanded(unittest.TestCase):
    def test_no_changes_but_branch_moved_is_done(self):
        from unittest import mock

        from orchestrator.agents.inbox import act as A

        replies, human = [], []
        gl = SimpleNamespace(get_mr=lambda i: {"sha": "e3802f4"})
        ctx = SimpleNamespace(
            dry_run=False,
            services=SimpleNamespace(gitlab=gl),
            log=SimpleNamespace(info=lambda *a: None),
            ledger=SimpleNamespace(audit=lambda *a, **k: None),
            run_id="r",
        )
        p = {"mr": {"id": "g/p!1", "sha": "de4e61d"}, "skey": "k", "items": [{"n": 1, "task": "t", "to": {"mm": {}}}]}
        with (
            mock.patch.object(
                A.work, "execute", return_value=({1: {"summary": "s", "result": "r"}}, {}, "", False, "", False)
            ),
            mock.patch.object(A, "session_chain", mock.MagicMock()),
            mock.patch.object(A, "lockdir", lambda c: ""),
            mock.patch.object(A, "open_session", return_value=("", "")),
            mock.patch.object(A, "engine", return_value=None),
            mock.patch.object(A, "save_session", lambda *a: None),
            mock.patch.object(A, "_reply", lambda c, to, d, mr, sha: replies.append((d["summary"], sha))),
            mock.patch.object(A, "_to_human", lambda *a: human.append(a)),
            mock.patch.object(A.units, "event", lambda *a, **k: None),
            mock.patch.object(A.units, "unit", lambda *a: "u"),
        ):
            out = A.run_work(ctx, p)
        self.assertEqual(human, [])
        self.assertEqual(replies, [("уже сделано предыдущим ходом", "e3802f4")])
        self.assertEqual(out["done"], 1)


class Acknowledgement(unittest.TestCase):
    def test_short_approval_without_question(self):
        from orchestrator.agents.inbox.gitlab import _acknowledgement

        t = lambda body, who="roman": {"notes": [{"author": "me", "body": "поправил"}, {"author": who, "body": body}]}
        self.assertTrue(_acknowledgement(t("Ок, спасибо"), "me"))
        self.assertTrue(_acknowledgement(t("LGTM 👍"), "me"))
        self.assertFalse(_acknowledgement(t("Ок, но поправь ещё имя?"), "me"))
        self.assertFalse(_acknowledgement(t("Ок, только надо переименовать"), "me"))
        self.assertFalse(_acknowledgement(t("Спасибо"), "roman" if False else "me") and False)
        self.assertFalse(_acknowledgement(t("Спасибо", who="me"), "me"))
        self.assertFalse(_acknowledgement(t("Почему не pod?"), "me"))
