"""Уведомление «что сделал»: строки юзкейса → одно сообщение на прогон; ❗ — раз на ключ."""

import os
import tempfile
import unittest
from types import SimpleNamespace

from orchestrator.agents import fix_pipeline as FP
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.runtime.runner import Runner
from orchestrator.services import FakeGitlab


class MM:
    def __init__(self):
        self.sent = []

    def post(self, target, text):
        self.sent.append((target, text))


MR = {"id": "g/p!7", "iid": 7, "project": "g/p", "title": "t", "author": "me", "mine": True, "threads": [],
      "target": "master", "behind": True, "ci": {"status": "success"}, "diff": "", "sha": "abc",
      "web_url": "https://gl/g/p/-/merge_requests/7", "merge_status": "need_rebase"}


class TestNotify(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.mkdtemp(prefix="nt_")
        os.makedirs(os.path.join(self.tmp, "traces"))
        self.ledger = Ledger(os.path.join(self.tmp, "ledger.sqlite3"))
        self.mm, self.gl = MM(), FakeGitlab([dict(MR)])
        self.st = Settings({"workspace": self.tmp, "state_dir": self.tmp,
                            "notify": {"channel": "chan", "skip_jobs": ["chat"]}})

    def _runner(self):
        def factory(run_id, dry):
            ctx = Context(self.st, SimpleNamespace(gitlab=self.gl, git=None, mattermost=self.mm), self.ledger,
                          Logger(quiet=True), dry_run=dry, run_id=run_id)
            ctx.lockdir = self.tmp
            return ctx
        return Runner(factory, self.ledger)

    def test_one_message_per_run_with_mr_link(self):
        def agent(ctx, _):
            ctx.report(ctx.services.gitlab.get_mr("g/p!7"), "ребейз, push")
            ctx.bind(agent="x").report("ADAS-1", "комментарий в задаче")  # bind — тот же список
        self._runner().run(agent, dry_run=False, job="fix-pipeline")
        self.assertEqual(len(self.mm.sent), 1)
        target, text = self.mm.sent[0]
        self.assertEqual(target, "chan")
        self.assertIn("**fix-pipeline**", text)
        self.assertIn("• [p!7](https://gl/g/p/-/merge_requests/7) — ребейз, push", text)
        self.assertIn("• ADAS-1 — комментарий в задаче", text)
        self.assertNotIn("audit --run", text)  # служебная строка прогона убрана

    def test_silent_when_dry_empty_or_skipped_job(self):
        r = self._runner()
        r.run(lambda ctx, _: ctx.report("x", "y"), dry_run=True, job="fix-pipeline")
        r.run(lambda ctx, _: None, dry_run=False, job="fix-pipeline")
        r.run(lambda ctx, _: ctx.report("x", "y"), dry_run=False, job="chat")
        self.assertEqual(self.mm.sent, [])

    def test_human_once_per_key(self):
        def agent(ctx, _):
            ctx.report("g/p!7", "❗ к тебе: z", once="k1")
        r = self._runner()
        r.run(agent, dry_run=False, job="fix-pipeline")
        r.run(agent, dry_run=False, job="fix-pipeline")
        self.assertEqual(len(self.mm.sent), 1)

    def test_fix_pipeline_rebase_reports(self):
        def agent(ctx, _):
            return FP.fix_pipeline_one(ctx, ctx.services.gitlab.get_mr("g/p!7"))
        self._runner().run(agent, dry_run=False, job="fix-pipeline")
        self.assertEqual(len(self.mm.sent), 1)
        self.assertIn("ребейз: серверный rebase на master, push", self.mm.sent[0][1])



class TestDisclosure(unittest.TestCase):
    """Всё, что уходит людям, помечено как ответ ИИ-ассистента — один раз."""

    def test_mark_once(self):
        from orchestrator.services.disclosure import DEFAULT, mark

        out = mark("Готово, поправил.")
        self.assertTrue(out.endswith(DEFAULT))
        self.assertEqual(mark(out), out)  # описание MR обновляется — не дублируем
        self.assertEqual(mark(""), "")

    def test_can_be_disabled(self):
        import os
        from unittest import mock

        from orchestrator.services.disclosure import mark

        with mock.patch.dict(os.environ, {"ORC_AI_NOTE": ""}):
            self.assertEqual(mark("x"), "x")

if __name__ == "__main__":
    unittest.main()
