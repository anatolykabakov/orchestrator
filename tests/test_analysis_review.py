"""analysis_review: задача на анализ — выводы по пунктам «Результат», противоречия, команда «в ревью»."""

import json
import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents.care.tickets import analysis_review as A
from orchestrator.agents.inbox import mm as MM
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.services import FakeGitlab, FakeJira
from orchestrator.services.engines.base import EngineBase

DESC = (
    "Результат\n- Вердикт по А: какое изменение между мостом 2.6.5 и мостом 2.7.0 даёт осцилляции.\n"
    "- Рекомендация: можно ли вливать 2.7.0 без миграции"
)


class Eng(EngineBase):
    def __init__(self, data):
        self.data, self.prompts = data, []

    def run_json(self, prompt, **kw):
        self.prompts.append(prompt)
        return self.data, "ses_a"


class TestAnalysisReview(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.tmp, "traces"))
        self.ledger = Ledger(os.path.join(self.tmp, "ledger.sqlite3"))
        comments = [
            {"id": "1", "login": "me", "at": 1, "body": "задержка 480 мс в регуляторе"},
            {"id": "2", "login": "ivan", "at": 2, "body": "а что с 2.6.5?"},
            {"id": "3", "login": "me", "at": 3, "body": "исправление: задержки в регуляторе нет"},
        ]
        self.jira = FakeJira(
            [{"id": "ADAS-9", "title": "Анализ", "summary": "Анализ", "description": DESC, "comments_full": comments}]
        )
        self.ledger.set_state("task.ADAS-9.plan", json.dumps({"type": "analysis", "steps": []}))

    def _ctx(self, eng):
        services = SimpleNamespace(jira=self.jira, gitlab=FakeGitlab([]), opencode=eng)
        return Context(
            Settings({"workspace": self.tmp}), services, self.ledger, Logger(quiet=True), dry_run=False, run_id="r1"
        )

    def test_missing_and_contradiction(self):
        eng = Eng(
            {
                "complete": False,
                "summary": "s",
                "items": [
                    {
                        "quote": "Вердикт по А: какое изменение между мостом 2.6.5 и мостом 2.7.0 даёт осцилляции",
                        "status": "missing",
                        "missing": "нет сравнения с 2.6.5",
                    },
                    {"quote": "придуманный пункт которого нет", "status": "missing", "missing": "x"},
                ],
                "contradictions": [
                    {"earlier": 1, "later": 2, "what": "знак задержки"},
                    {"earlier": 2, "later": 9, "what": "битая ссылка"},
                ],
            }
        )
        with mock.patch.object(A.identity, "login", return_value="me"):
            ctx = self._ctx(eng)
            items = A.select(ctx, None)
            self.assertEqual(len(items[0]["comments"]), 2)  # только мои
            out = A.review_one(ctx, items[0])
            self.assertEqual((out["missing"], out["contradictions"]), (1, 1))
            self.assertTrue(any("опровергается комментарием #2" in r for r in ctx.reports))
            self.assertTrue(any("`продолжи ADAS-9" in r for r in ctx.reports))
            self.assertEqual(A.select(ctx, None), [])  # те же комментарии — повторно не проверяем

    def test_complete_asks_to_review_and_command_transitions(self):
        eng = Eng({"complete": True, "summary": "регресса нет", "items": [], "contradictions": []})
        with mock.patch.object(A.identity, "login", return_value="me"):
            ctx = self._ctx(eng)
            A.review_one(ctx, A.select(ctx, None)[0])
        self.assertTrue(any("`в ревью ADAS-9`" in r for r in ctx.reports))
        self.assertIn("переведена в In Review", A.review_by_command(ctx, "ADAS-9"))
        self.assertEqual(self.jira.transitions, [("ADAS-9", "In Review")])
        self.assertIn("регресса нет", self.jira.commented[-1][1])

    def test_corrections_do_not_block_review(self):
        """04.12 ADAS-55514: поздний комментарий сам исправляет ранний — поправка, не «❗ противоречие»: итог ясен,
        задача сдана; старый формат (противоречия без поля corrections) проверяется ещё раз."""
        from orchestrator.services import units

        import hashlib

        sig = hashlib.sha1(b"1 3").hexdigest()[:16]  # мои комментарии #1 и #3 — кэш уже на них
        units.put(self.ledger, "ADAS-9", "analysis", {"sig": sig, "complete": True, "contradictions": [{}]})
        eng = Eng(
            {
                "complete": True,
                "summary": "s",
                "items": [],
                "corrections": [{"earlier": 1, "later": 2, "what": "задержки в регуляторе нет"}],
                "contradictions": [],
            }
        )
        with mock.patch.object(A.identity, "login", return_value="me"):
            ctx = self._ctx(eng)
            items = A.select(ctx, None)
            self.assertEqual([i["sig"] for i in items], [sig])  # те же комментарии, но старый формат — заново
            out = A.review_one(ctx, items[0])
        self.assertEqual(out["contradictions"], 0)
        st = units.get(self.ledger, "ADAS-9", "analysis")
        self.assertEqual(st["corrections"][0]["later"], 2)
        self.assertTrue(any("`в ревью ADAS-9`" in r for r in ctx.reports))  # поправка закрытию не мешает
        self.assertFalse(any("опровергается" in r for r in ctx.reports))
        self.assertIn("поздние поправки выводов 1", units.pipeline(units.load(self.ledger, "ADAS-9")))
        self.assertEqual(A.select(ctx, None), [])

    def test_manual_analysis_ticket_by_text(self):
        self.ledger._w("DELETE FROM state WHERE key='task.ADAS-9.plan'")
        ctx = self._ctx(Eng({}))
        self.assertTrue(A.is_analysis(ctx, "ADAS-9", {"title": "Анализ осцилляций DA", "messages": []}))
        self.assertTrue(
            A.is_analysis(
                ctx, "ADAS-9", {"title": "x", "messages": [{"text": "Что сделать\nh3. Результат\n- Вердикт"}]}
            )
        )
        self.assertFalse(
            A.is_analysis(
                ctx, "ADAS-9", {"title": "Добавить поле в DaDebug", "messages": [{"text": "Что сделать: поле"}]}
            )
        )
        self.ledger.set_state("task_review.ADAS-9", json.dumps({"code_task": True}))
        self.assertFalse(A.is_analysis(ctx, "ADAS-9", {"title": "Анализ", "messages": []}))  # ревью сказало «код»

    def test_tickets_cached_between_jobs(self):
        from orchestrator.agents.care.tickets.ticket_mrs import my_tickets

        ctx = self._ctx(Eng({}))
        with mock.patch.object(self.jira, "poll", wraps=self.jira.poll) as p:
            my_tickets(ctx)
            my_tickets(ctx)
        self.assertEqual(p.call_count, 1)


if __name__ == "__main__":
    unittest.main()


class TestAwaitingOwner(unittest.TestCase):
    def test_task_waiting_for_owner_is_skipped(self):
        t = TestAnalysisReview()
        t.setUp()
        t.ledger.set_state(
            "task.ADAS-9.plan", json.dumps({"type": "analysis", "steps": [], "needs": "подтвердить (а)–(в)"})
        )
        with mock.patch.object(A.identity, "login", return_value="me"):
            self.assertEqual(A.select(t._ctx(Eng({})), None), [])
