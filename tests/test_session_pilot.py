import os
import tempfile
import unittest

from orchestrator_mvp.bootstrap import build_environment
from orchestrator_mvp.core import registry, TaskSession
from orchestrator_mvp.runtime import Runner
from orchestrator_mvp.services.llm import ScriptedBackend


class TestFixCommentsSessionPilot(unittest.TestCase):
    """Пилот «задача=сессия» в fix_comments: решения по тикету персистятся и переиспользуются."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="orc_fcsp_")
        backend = ScriptedBackend(default="verdict: discuss\nwhy: нужен человек по ADAS-52774")
        self.env = build_environment(self.dir, quiet=True, backend=backend)
        self.runner = Runner(self.env.ctx_factory, self.env.ledger)
        # MR с тикетом в заголовке (иначе ticket пуст → сессии нет) и неразрешённым тредом
        self.env.services.gitlab.mrs = [{
            "id": "lmb!999", "project": "adas/software/local_map_builder",
            "title": "ADAS-52774: LMB widen lane window", "branch": "feature/x",
            "author": "anatoly.kabakov", "mine": True, "diff": "",
            "threads": [{"id": "th1", "line": 5, "text": "add a test please", "resolved": False}],
        }]

    def test_decisions_persist_to_task_session(self):
        out = self.runner.run(registry.resolve("fix_comments"), dry_run=False)
        self.assertEqual(out.status, "ok")
        store = self.env.services.sessions
        self.assertIn("ADAS-52774", store.list())
        msgs = store.load("ADAS-52774")["messages"]
        kinds = [m.get("kind") for m in msgs]
        self.assertIn("decision", kinds)       # решение записано
        self.assertIn("result", kinds)         # итог записан
        dec = next(m for m in msgs if m.get("kind") == "decision")
        self.assertEqual(dec["mr"], "lmb!999")    # указатели для recall
        self.assertEqual(dec["thread"], "th1")

    def test_recall_digest_available_for_next_run(self):
        self.runner.run(registry.resolve("fix_comments"), dry_run=False)
        ts = TaskSession.open(os.path.join(self.dir, "sessions"), "ADAS-52774")
        self.assertTrue(ts.digest())           # следующий ран получит непустой recall

    def test_decision_persisted_even_if_do_fixes_raises(self):
        # регрессия деплоя: _do_fixes кидает SkipItem (нет чекаута/verify) → решения
        # должны СОХРАНИТЬСЯ (save до _do_fixes), иначе сессия пустая каждый ран
        import orchestrator_mvp.agents.fix_comments as fc
        from orchestrator_mvp.core.errors import SkipItem
        orig = fc._do_fixes
        self.addCleanup(lambda: setattr(fc, "_do_fixes", orig))
        fc._do_fixes = lambda ctx, mr, preamble, fixes: (_ for _ in ()).throw(SkipItem("boom"))
        out = self.runner.run(registry.resolve("fix_comments"), dry_run=False)
        self.assertEqual(out.status, "ok")     # ForEach collect — MR пропущен, пайплайн ок
        msgs = self.env.services.sessions.load("ADAS-52774")["messages"]
        self.assertTrue(any(m.get("kind") == "decision" for m in msgs))

    def test_unfixable_repo_degrades_to_human_breaks_loop(self):
        # чекаут недоступен (clone падает) + вердикт fix → тред отдаётся человеку и МЕТИТСЯ,
        # иначе fix-треды переоцениваются каждый ран (петля, жжёт qwen)
        import orchestrator_mvp.agents.fix_comments as fc
        self.env.services.llm.control.backend.default = "verdict: fix\ntask: поправить\nwhy: тут"
        orig = fc.ensure_repo
        self.addCleanup(lambda: setattr(fc, "ensure_repo", orig))
        fc.ensure_repo = lambda *a, **k: None          # чекаут/клон недоступен
        out = self.runner.run(registry.resolve("fix_comments"), dry_run=False)
        self.assertEqual(out.status, "ok")
        self.assertTrue(self.env.ledger.done("fc_handled", "lmb!999#th1"))  # петля разомкнута

    def test_no_ticket_no_session(self):
        # MR без ADAS-NNNNN — сессию не заводим, поведение не меняется
        self.env.services.gitlab.mrs[0]["title"] = "LMB widen window"
        out = self.runner.run(registry.resolve("fix_comments"), dry_run=False)
        self.assertEqual(out.status, "ok")
        self.assertEqual(self.env.services.sessions.list(), [])


class TestRecallInTaskContext(unittest.TestCase):
    """Фаза 5: recall подмешан в build_task_context — читают все агенты, единой точкой."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="orc_recall_")
        self.env = build_environment(self.dir, quiet=True)

    def test_build_task_context_includes_recall(self):
        from orchestrator_mvp.agents.taskctx import build_task_context, session
        ctx = self.env.ctx_factory("t1", False)
        session(ctx, "ADAS-52774").event(
            "decision", "covered", mr="ldw!29", ref="adcu_soc_sw!2819").save()
        tc = build_task_context(ctx, "ADAS-52774")
        self.assertIn("ПРОШЛЫЕ РЕШЕНИЯ", tc)            # recall встроен
        self.assertIn("covered", tc)                    # прошлое решение видно

    def test_recall_can_be_disabled(self):
        from orchestrator_mvp.agents.taskctx import build_task_context, session
        ctx = self.env.ctx_factory("t2", False)
        session(ctx, "ADAS-1").event("decision", "fix", mr="x!1").save()
        self.assertNotIn("ПРОШЛЫЕ РЕШЕНИЯ", build_task_context(ctx, "ADAS-1", recall=False))


class TestVerboseAudit(unittest.TestCase):
    """--verbose: весь диалог модели (IN/OUT) пишется в audit per-run."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="orc_vb_")
        backend = ScriptedBackend(default="verdict: discuss\nwhy: нужен человек", verbose=True)
        self.env = build_environment(self.dir, quiet=True, backend=backend, verbose=True)
        self.runner = Runner(self.env.ctx_factory, self.env.ledger)
        self.env.services.gitlab.mrs = [{
            "id": "lmb!777", "project": "adas/software/local_map_builder",
            "title": "ADAS-52774: x", "branch": "feature/x", "author": "anatoly.kabakov",
            "mine": True, "diff": "",
            "threads": [{"id": "t1", "line": 1, "text": "add a test", "resolved": False}],
        }]

    def test_model_io_recorded_to_audit(self):
        out = self.runner.run(registry.resolve("fix_comments"), dry_run=False)
        llm = [a for a in self.env.ledger.audit_for_run(out.run_id) if a["action"] == "llm"]
        self.assertTrue(llm)                             # диалог модели записан
        self.assertIn("IN:", llm[0]["detail"])
        self.assertIn("===OUT===", llm[0]["detail"])
        self.assertIn("verdict: discuss", llm[0]["detail"])   # ответ модели виден

    def test_verbose_off_no_llm_audit(self):
        env = build_environment(self.dir + "2", quiet=True,
                                backend=ScriptedBackend(default="verdict: discuss"))  # verbose off
        env.services.gitlab.mrs = self.env.services.gitlab.mrs
        runner = Runner(env.ctx_factory, env.ledger)
        out = runner.run(registry.resolve("fix_comments"), dry_run=False)
        self.assertFalse([a for a in env.ledger.audit_for_run(out.run_id) if a["action"] == "llm"])


class TestChatThreadRecall(unittest.TestCase):
    """Фаза 5б: второй @qwen в том же треде видит изначальный вопрос и прошлые ходы."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="orc_chat_")
        self.backend = ScriptedBackend(default="Ответ ассистента.")
        self.env = build_environment(self.dir, quiet=True, backend=self.backend)

    def test_followup_sees_opener_and_prior_turn(self):
        from orchestrator_mvp.agents.chat import handle_one
        ctx = self.env.ctx_factory("r1", True)          # dry → без mattermost
        base = {"root_id": "root1", "channel_id": "c1"}
        handle_one(ctx, {**base, "post_id": "p1", "text": "@qwen как дела с ADAS-52774?"})
        self.backend.calls.clear()
        handle_one(ctx, {**base, "post_id": "p2", "text": "@qwen а что по срокам?"})
        prompt = "\n".join(self.backend.calls)
        self.assertIn("ПРЕДЫДУЩИЕ ХОДЫ", prompt)         # recall подмешан
        self.assertIn("как дела с ADAS-52774", prompt)   # виден изначальный вопрос треда
        self.assertIn("Ответ ассистента", prompt)        # виден прошлый ответ

    def test_first_message_no_recall(self):
        from orchestrator_mvp.agents.chat import handle_one
        ctx = self.env.ctx_factory("r2", True)
        handle_one(ctx, {"root_id": "rootX", "channel_id": "c1", "post_id": "p1",
                         "text": "@qwen первый вопрос"})
        self.assertNotIn("ПРЕДЫДУЩИЕ ХОДЫ", "\n".join(self.backend.calls))  # пустой тред — без recall


class TestReviewSessionPilot(unittest.TestCase):
    """mr_review пишет трейс ревью в сессию тикета (Фаза 3)."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="orc_rsp_")
        self.env = build_environment(self.dir, quiet=True)   # демо-бэкенд (findings по роли)
        self.runner = Runner(self.env.ctx_factory, self.env.ledger)
        self.env.services.gitlab.mrs = [{
            "id": "appware!777", "project": "adas/software/appware",
            "title": "ADAS-50694: AW DA adapter", "branch": "feature/aw",
            "author": "zein.alabedeen", "mine": False, "sha": "deadbeef",
            "diff": "--- a/x.cpp\n+++ b/x.cpp\n@@\n+risky change", "threads": [],
        }]

    def test_review_trace_persisted(self):
        out = self.runner.run(registry.resolve("mr_review"), dry_run=False)
        self.assertEqual(out.status, "ok")
        msgs = self.env.services.sessions.load("ADAS-50694")["messages"]
        kinds = [m.get("kind") for m in msgs]
        self.assertIn("review-run", kinds)               # факт ревью записан в память задачи


if __name__ == "__main__":
    unittest.main()
