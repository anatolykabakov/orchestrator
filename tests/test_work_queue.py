"""Очередь work (ledger) и адаптер MM: вопрос — ответ сразу, «похоже на работу» — «взял» и ход из очереди."""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents.inbox import mm as MM
from orchestrator.agents.inbox import queue as Q
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings, parse_yaml

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
WORDS = {"inbox": {"mm_work_words": ["проанализируй", "в фоне"]}}


class TestLedgerQueue(unittest.TestCase):
    def test_lifecycle_and_restart(self):
        lg = Ledger()
        a = lg.work_enqueue("mm.chat", "p1", "{}")
        self.assertIsNotNone(a)
        self.assertIsNone(lg.work_enqueue("mm.chat", "p1", "{}"))  # тот же ключ — не дублируем
        lg.work_enqueue("mm.chat", "p2", "{}")
        got = lg.work_claim(1)
        self.assertEqual([(r["key"], r["status"], r["attempts"]) for r in got], [("p1", "running", 1)])
        # процесс убит посреди хода — на старте снова queued, первой в очереди
        self.assertEqual(lg.work_requeue(), 1)
        self.assertEqual([r["key"] for r in lg.work_items("queued")], ["p1", "p2"])
        r = lg.work_claim(1)[0]
        self.assertEqual(r["attempts"], 2)
        lg.work_finish(r["id"], "done", "ok")
        self.assertEqual(lg.work_items("done")[0]["key"], "p1")
        self.assertEqual(lg.work_requeue(), 0)


class Oc:
    def __init__(self, fail=0):
        self.prompts, self.kw, self.fail = [], [], fail

    def run(self, prompt, **kw):
        if self.fail:
            self.fail -= 1
            raise RuntimeError("модель недоступна")
        self.prompts.append(prompt)
        self.kw.append(kw)
        return "итог анализа", "ses_c"


class TestMmQueue(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.tmp, "traces"))
        self.ledger = Ledger(os.path.join(self.tmp, "l.sqlite3"))
        self.replies = []
        self.mm = SimpleNamespace(reply=lambda ch, text, root_id=None: self.replies.append((root_id, text)))

    def ctx(self, oc, settings=WORDS, dry=False):
        return Context(Settings({"workspace": self.tmp, **settings}), SimpleNamespace(opencode=oc, mattermost=self.mm),
                       self.ledger, Logger(quiet=True), dry_run=dry, run_id="r1")

    MSG = {"post_id": "p1", "root_id": "r0", "channel_id": "c1", "text": "@qwen проанализируй беги ADAS-1"}

    def test_question_answered_now(self):
        oc = Oc()
        with mock.patch.object(MM, "resolve_ticket", return_value=""):
            MM.handle_one(self.ctx(oc), {**self.MSG, "text": "@qwen что такое EKF?"})
        self.assertEqual(len(oc.prompts), 1)
        self.assertEqual(self.replies, [("r0", "итог анализа")])
        self.assertEqual(self.ledger.work_items(), [])
        self.assertTrue(self.ledger.done("chat", "p1"))

    def test_work_queued_then_same_turn_from_queue(self):
        oc = Oc()
        with mock.patch.object(MM, "resolve_ticket", return_value="ADAS-1"):
            out = MM.handle_one(self.ctx(oc), self.MSG)
            self.assertEqual(oc.prompts, [])  # без модели
            self.assertTrue(out["queued"])
            self.assertTrue(self.replies[0][1].startswith("взял: проанализируй беги ADAS-1"))
            self.assertEqual(self.replies[0][0], "r0")
            self.assertTrue(self.ledger.done("chat", "p1"))  # poll больше не возьмёт
            self.assertEqual(MM.handle_one(self.ctx(oc), self.MSG)["queued"], None)  # повтор — не дублируем
            # джоба work: тот же свободный ход, та же сессия треда, итог — в тред
            self.ledger.set_state("opencode.session.thread-r0", "ses_old")
            res = Q.work_queue(self.ctx(oc), None)
        self.assertEqual(res["done"], 1)
        self.assertEqual(self.replies[-1], ("r0", "итог анализа"))
        self.assertEqual(oc.kw[0]["resume"], "ses_old")
        self.assertEqual(self.ledger.work_items("done")[0]["key"], "p1")
        # промпт — побайтно как у синхронного ответа чата (снимок tests/snapshots/chat.txt)
        with open(os.path.join(HERE, "tests", "snapshots", "chat.txt"), encoding="utf-8") as f:
            self.assertEqual(oc.prompts[0], f.read())

    def test_failure_retried_then_failed_to_human(self):
        oc = Oc(fail=5)
        ctx = self.ctx(oc)
        with mock.patch.object(MM, "resolve_ticket", return_value=""):
            MM.handle_one(ctx, self.MSG)
            Q.work_queue(self.ctx(oc), None)
            self.assertEqual(self.ledger.work_items("queued")[0]["attempts"], 1)  # повторю
            c2 = self.ctx(oc)
            Q.work_queue(c2, None)
        self.assertEqual(self.ledger.work_items("failed")[0]["key"], "p1")
        self.assertTrue(any("❗ к тебе" in r for r in c2.reports))

    def test_dry_does_not_queue(self):
        oc = Oc()
        with mock.patch.object(MM, "resolve_ticket", return_value=""):
            MM.handle_one(self.ctx(oc, dry=True), self.MSG)
        self.assertEqual(self.ledger.work_items(), [])
        self.assertFalse(self.ledger.done("chat", "p1"))
        self.assertEqual(self.replies, [])

    def test_no_words_configured_answers_now(self):
        oc = Oc()
        with mock.patch.object(MM, "resolve_ticket", return_value=""):
            MM.handle_one(self.ctx(oc, settings={}), self.MSG)
        self.assertEqual(len(oc.prompts), 1)


class TestJobs(unittest.TestCase):
    def test_work_job_background(self):
        def load(name):
            with open(os.path.join(HERE, "config", name), encoding="utf-8") as f:
                return parse_yaml(f.read())

        jobs, st = load("jobs.yaml")["jobs"], load("settings.yaml")
        self.assertEqual(jobs["work"]["pipeline"], "work")
        self.assertNotIn("work", st["loop"]["priority_jobs"])  # фон: без приоритета на слот модели
        self.assertIn("chat", st["loop"]["priority_jobs"])


if __name__ == "__main__":
    unittest.main()


class TestTicketFromThread(unittest.TestCase):
    """«Оформи задачей» в треде MM → тикет на меня, сессия треда = сессия задачи, ссылка в тред."""

    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.tmp, "traces"))
        self.ledger = Ledger(os.path.join(self.tmp, "l.sqlite3"))
        self.ledger.set_state("opencode.session.thread-r0", "ses_thread")
        self.replies = []
        self.mm = SimpleNamespace(reply=lambda ch, text, root_id=None: self.replies.append((root_id, text)))
        self.jira = __import__("orchestrator.services", fromlist=["FakeJira"]).FakeJira([])
        self.n0 = len(self.jira.tickets)  # FakeJira([]) — с демо-тикетами
        self.seen = []

    def ctx(self, answer, dry=False, settings=None):
        seen = self.seen

        class Oc:
            def run_json(self, prompt, **kw):
                seen.append(kw)
                return answer, "ses_thread"

        return Context(Settings({"workspace": self.tmp, **(settings or {})}),
                       SimpleNamespace(opencode=Oc(), mattermost=self.mm, jira=self.jira),
                       self.ledger, Logger(quiet=True), dry_run=dry, run_id="r1")

    MSG = {"post_id": "p1", "root_id": "r0", "channel_id": "c1", "text": "@qwen заведи задачу по этому"}

    def test_live_creates_assigns_binds_session(self):
        ctx = self.ctx({"summary": "Гейт  скачка\nполосы", "description": "что и зачем"},
                       settings={"inbox": {"ticket_project": "LMB", "ticket_type": "Bug"}})
        with mock.patch.object(MM.identity, "login", return_value="me"), \
             mock.patch.object(MM.identity, "jira_url", return_value="https://jira"):
            out = MM.handle_one(ctx, self.MSG)
        key = out["ticket"]
        t = self.jira.tickets[-1]
        self.assertEqual((t["id"], t["title"], t["type"], t["description"]), (key, "Гейт скачка полосы", "Bug", "что и зачем"))
        self.assertTrue(key.startswith("LMB-"))
        self.assertEqual(self.jira.assigned, [(key, "me")])
        self.assertEqual(self.ledger.get_state(f"opencode.session.{key}"), "ses_thread")
        self.assertEqual(self.seen[0]["resume"], "ses_thread")  # ход — в сессии треда
        self.assertEqual(self.seen[0]["agent"], "orc-reader")
        self.assertIn(f"[{key}](https://jira/browse/{key})", self.replies[0][1])
        self.assertEqual(self.replies[0][0], "r0")
        self.assertTrue(self.ledger.done("chat", "p1"))

    def test_dry_only_draft(self):
        ctx = self.ctx({"summary": "Гейт", "description": "d"}, dry=True)
        out = MM.handle_one(ctx, self.MSG)
        self.assertEqual(out["draft"], "Гейт")
        self.assertEqual(len(self.jira.tickets), self.n0)
        self.assertEqual(self.replies, [])
        self.assertFalse(self.ledger.done("chat", "p1"))
        with open(os.path.join(self.tmp, "traces", "oc-ticket-r1.md"), encoding="utf-8") as f:
            self.assertIn("# Гейт", f.read())

    def test_unparsed_retried(self):
        from orchestrator.core.errors import SkipItem

        with self.assertRaises(SkipItem):
            MM.handle_one(self.ctx({"oops": 1}), self.MSG)
        self.assertEqual(len(self.jira.tickets), self.n0)
        self.assertFalse(self.ledger.done("chat", "p1"))
