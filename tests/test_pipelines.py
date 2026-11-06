import tempfile
import unittest

from orchestrator_mvp.bootstrap import build_environment
from orchestrator_mvp.core import registry
from orchestrator_mvp.runtime import Runner


class PipelineBase(unittest.TestCase):
    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="orc_mvp_")
        self.env = build_environment(self.dir, quiet=True)
        self.runner = Runner(self.env.ctx_factory, self.env.ledger)
        # офлайн нет реального git — подменяем push на запись ветки (успех)
        import orchestrator_mvp.agents.fix_comments as _fc
        import orchestrator_mvp.agents.fix_pipeline as _fp
        self.pushed = []
        fake_push = lambda wt, branch, log=None, remote=None: (self.pushed.append(branch) or True)
        _fc.push_branch = fake_push
        _fp.push_branch = fake_push


class TestReview(PipelineBase):
    def test_dry_run_posts_nothing(self):
        out = self.runner.run(registry.resolve("mr_review"), dry_run=True, job="mr-review")
        self.assertEqual(out.status, "ok")
        # нашёл дефект в appware MR, но в dry наружу не писал
        self.assertGreaterEqual(out.value["findings"], 1)
        self.assertEqual(out.value["posted"], 0)
        self.assertEqual(self.env.services.gitlab.posted, [])

    def test_live_run_posts_comment(self):
        out = self.runner.run(registry.resolve("mr_review"), dry_run=False, job="mr-review")
        self.assertEqual(out.status, "ok")
        self.assertGreaterEqual(out.value["posted"], 1)
        self.assertGreaterEqual(len(self.env.services.gitlab.posted), 1)

    def test_runbook_reaches_model_first(self):
        self.runner.run(registry.resolve("mr_review"), dry_run=True)
        calls = self.env.services.llm.backend.calls
        self.assertTrue(any("РУНБУК" in c for c in calls),
                        "рунбук проекта должен материализоваться в анализ первым")

    def test_reviewer_uses_tools_for_context(self):
        # ханк трогает da_node.cpp, но ревьюер через callers находит вызов и из
        # safety_monitor.cpp — это попадает в вердикт (JIT-ретрив, не дамп)
        out = self.runner.run(registry.resolve("mr_review"), dry_run=True)
        self.assertGreaterEqual(out.value["tool_steps"], 1)     # цикл дёрнул инструмент
        note = out.value["details"][0]["findings"][0]["note"]
        self.assertIn("safety_monitor.cpp", note)               # контекст из инструмента

    def test_mine_mr_filtered_out(self):
        out = self.runner.run(registry.resolve("mr_review"), dry_run=True)
        reviewed_ids = [d["mr"] for d in out.value["details"]]
        self.assertNotIn("lmb!151", reviewed_ids)  # мой MR не ревьюим


class TestFixComments(PipelineBase):
    """Зеркало orcestra autofix: fix (verify→push) / discuss (человеку) / ignore."""

    def _verify_green(self):
        import orchestrator_mvp.agents.fix_comments as fc
        _o = fc.build_ok
        self.addCleanup(lambda: setattr(fc, "build_ok", _o))
        fc.build_ok = lambda *a, **k: True

    def test_fix_verdict_pushes_after_verify(self):
        self._verify_green()
        gl = self.env.services.gitlab
        out = self.runner.run(registry.resolve("fix_comments"), dry_run=False)
        self.assertEqual(out.status, "ok")
        self.assertGreaterEqual(out.value["fixed"], 1)
        self.assertTrue(self.pushed)                        # запушено только после verify
        self.assertTrue(gl.replies)
        self.assertNotEqual(gl.unresolved_threads("lmb!151"), [])   # тред не резолвим

    def test_no_verify_command_no_push(self):
        # verify обязателен: нет build-команды → False → НЕ пушим (orcestra autofix)
        out = self.runner.run(registry.resolve("fix_comments"), dry_run=False)
        self.assertEqual(out.status, "ok")
        self.assertEqual(self.pushed, [])

    def test_dry_no_push(self):
        self._verify_green()
        out = self.runner.run(registry.resolve("fix_comments"), dry_run=True)
        self.assertEqual(self.pushed, [])
        self.assertEqual(self.env.services.gitlab.replies, [])

    def test_foreign_mr_not_touched(self):
        self._verify_green()
        self.runner.run(registry.resolve("fix_comments"), dry_run=False)
        self.assertNotIn("appware!299", self.env.services.gitlab.pushes)

    def test_coder_cant_fix_goes_to_human(self):
        # кодер ничего не дал → «тут не чинится» → человеку (помечен, без пуша)
        from orchestrator_mvp.services import FakeGitlab
        import orchestrator_mvp.agents.fix_comments as fc
        self.env.services.llm.coder.implement = lambda *a, **k: {"ok": False, "files": []}
        mr = {"id": "ldw!29", "project": "adas/software/feature_implementation/ldw",
              "mine": True, "branch": "fix/ADAS-52486", "title": "ADAS-52486: LDW",
              "threads": [{"id": "t1", "text": "почему так?", "resolved": False,
                           "last_author": "pavel", "resolvable": True}]}
        gl = FakeGitlab(mrs=[mr])
        self.env.services.gitlab = gl
        ctx = self.env.ctx_factory("t", dry_run=False)
        out = fc.fix_comments_one(ctx, gl.open_mrs()[0])
        self.assertEqual(out["human"], 1)
        self.assertEqual(out["fixed"], 0)
        self.assertEqual(self.pushed, [])
        self.assertTrue(ctx.ledger.done("fc_handled", "ldw!29#t1"))   # дедуп: помечен

    def test_covered_posts_reply_no_coder(self):
        # решение в контексте = covered → ответ-ссылка, без кодера/пуша (как в эксперименте)
        from orchestrator_mvp.services import FakeGitlab
        import orchestrator_mvp.agents.fix_comments as fc
        _o = fc._decide
        self.addCleanup(lambda: setattr(fc, "_decide", _o))
        fc._decide = lambda *a: {"verdict": "covered", "mr": "adas/mw/adcu/adcu_soc_sw!2819",
                                 "reply": "покрывается adcu_soc_sw!2819 — переключение по флагу lmb_node",
                                 "task": "->", "why": "->"}
        called = {"coder": 0}
        self.env.services.llm.coder.implement = (
            lambda *a, **k: called.__setitem__("coder", called["coder"] + 1)
            or {"ok": False, "files": []})
        mr = {"id": "ldw!29", "project": "adas/software/feature_implementation/ldw",
              "mine": True, "branch": "fix/ADAS-52486", "title": "ADAS-52486: LDW",
              "threads": [{"id": "t1", "text": "нода LMB", "resolved": False,
                           "last_author": "pavel", "resolvable": True}]}
        gl = FakeGitlab(mrs=[mr])
        self.env.services.gitlab = gl
        ctx = self.env.ctx_factory("t", dry_run=False)
        out = fc.fix_comments_one(ctx, gl.open_mrs()[0])
        self.assertEqual(out["covered"], 1)
        self.assertEqual(called["coder"], 0)                      # никакой правки
        self.assertTrue(any("2819" in r["text"] for r in gl.replies))  # ответ-ссылка
        self.assertEqual(self.pushed, [])


class TestDecideGrounding(unittest.TestCase):
    """DECIDE заземлён на ТЕКУЩИЙ код у места коммента + system/user split + консерватизм."""

    def setUp(self):
        self.dir = tempfile.mkdtemp(prefix="orc_dec_")

    def _ctx(self, responder):
        from orchestrator_mvp.services.llm import ScriptedBackend
        env = build_environment(self.dir, quiet=True, backend=ScriptedBackend(responder=responder))
        return env.ctx_factory("t", dry_run=True)

    def test_decide_is_agentic_with_tools_and_pointer(self):
        import orchestrator_mvp.agents.fix_comments as fc
        seen = {}
        ctx = self._ctx(lambda p: seen.update(p=p) or "verdict: covered\nconfidence: high\n")
        mr = {"id": "lmb!151", "project": "adas/software/local_map_builder",
              "branch": "feature/x", "title": "ADAS-1: x", "mine": True}
        t = {"id": "th1", "line": 2, "path": "lane.cpp", "author": "n", "text": "проверка imageFail?"}
        d = fc._decide(ctx, mr, t, "РЕПО: LMB строит LocalMap", None)
        self.assertIn("ROLE:decide-in-context", seen["p"])      # роль/формат/подсказка тулз в system
        self.assertIn("read_file", seen["p"])                   # подсказка «смотри код инструментами»
        self.assertIn("lane.cpp:2", seen["p"])                  # path:line-указатель в user
        self.assertEqual(d["verdict"], "covered")

    def test_decide_tools_include_code_and_mr_diff(self):
        import orchestrator_mvp.agents.fix_comments as fc
        ctx = self._ctx(lambda p: "verdict: discuss\n")
        mr = {"id": "lmb!151", "project": "adas/software/local_map_builder", "branch": "b"}
        tools = fc._decide_tools(ctx, mr)
        for name in ("read_file", "grep", "callers", "mr_diff"):
            self.assertIn(name, tools)                          # read-only доступ к коду + соседний дифф

    def test_missing_verdict_triggers_reask(self):
        import orchestrator_mvp.agents.fix_comments as fc
        calls = {"n": 0}

        def resp(p):
            calls["n"] += 1
            if calls["n"] == 1:
                return "reasoning: длинный разбор, но verdict не влез"   # вердикт не выдан
            return "verdict: fix\nconfidence: high\ntask: поправить X"    # до-прос вернул поля
        ctx = self._ctx(resp)
        mr = {"id": "lmb!151", "project": "adas/software/local_map_builder",
              "branch": "b", "title": "ADAS-1: x", "mine": True}
        t = {"id": "th1", "line": 0, "path": "", "author": "n", "text": "?"}
        d = fc._decide(ctx, mr, t, "", None)
        self.assertEqual(d["verdict"], "fix")        # ретрай восстановил вердикт, не дефолт
        self.assertGreaterEqual(calls["n"], 2)

    def test_low_confidence_fix_downgrades_to_discuss(self):
        import orchestrator_mvp.agents.fix_comments as fc
        ctx = self._ctx(lambda p: "verdict: fix\nconfidence: low\ntask: что-то поправить\n")
        mr = {"id": "lmb!151", "project": "adas/software/local_map_builder",
              "branch": "feature/x", "title": "ADAS-1: x", "mine": True}
        t = {"id": "th1", "line": 0, "path": "", "author": "n", "text": "может, иначе?"}
        d = fc._decide(ctx, mr, t, "", None)
        self.assertEqual(d["verdict"], "discuss")               # неуверенный fix → человеку


class TestFixPipeline(PipelineBase):
    def test_dry_diagnoses_but_writes_nothing(self):
        out = self.runner.run(registry.resolve("fix_pipeline"), dry_run=True)
        self.assertEqual(out.status, "ok")
        self.assertGreaterEqual(out.value["diagnose_steps"], 1)   # судья/диагност смотрел код
        self.assertEqual(self.env.services.gitlab.pushes, [])
        self.assertEqual(self.env.services.gitlab.rebased, [])
        self.assertEqual(self.env.services.gitlab.retried, [])

    def test_live_rebases_retries_and_codefixes(self):
        gl = self.env.services.gitlab
        out = self.runner.run(registry.resolve("fix_pipeline"), dry_run=False)
        self.assertEqual(out.status, "ok")
        # lmb!152: отставал + красный код → rebase, затем code-fix (реальный push)
        self.assertIn("lmb!152", gl.rebased)
        cf = next(d for d in out.value["details"] if d["mr"] == "lmb!152")
        self.assertTrue(cf["pushed"])
        self.assertTrue(self.pushed)
        # lmb!153: инфра-флейк → retry, без кодера и без пуша
        self.assertIn("lmb!153", gl.retried)
        r153 = next(d for d in out.value["details"] if d["mr"] == "lmb!153")
        self.assertEqual(r153["actions"], ["retry"])

    def test_codefix_actions_ordered_rebase_before_fix(self):
        out = self.runner.run(registry.resolve("fix_pipeline"), dry_run=False)
        detail = next(d for d in out.value["details"] if d["mr"] == "lmb!152")
        self.assertEqual(detail["actions"], ["rebase", "code-fix"])

    def test_infra_flake_uses_no_coder(self):
        # инфра-ветка не должна звать дорогой диагност-цикл
        out = self.runner.run(registry.resolve("fix_pipeline"), dry_run=False)
        flake = next(d for d in out.value["details"] if d["mr"] == "lmb!153")
        self.assertEqual(flake["diagnose_steps"], 0)
        self.assertEqual(flake["actions"], ["retry"])


class TestLintRoute(PipelineBase):
    def test_lint_routes_to_formatter_not_coder(self):
        from orchestrator_mvp.services import FakeGitlab
        from orchestrator_mvp.agents.fix_pipeline import fix_pipeline_one
        from orchestrator_mvp.core.errors import SkipItem
        called = {"coder": 0}
        self.env.services.llm.coder.implement = (
            lambda *a, **k: called.__setitem__("coder", called["coder"] + 1)
            or {"ok": False, "files": []})
        lint_mr = {"id": "p!1", "project": "p", "title": "t", "mine": True, "threads": [],
                   "behind": False, "ci": {"status": "failed", "kind": "lint"}}
        self.env.services.gitlab = FakeGitlab(mrs=[lint_mr])
        ctx = self.env.ctx_factory("t", dry_run=True)
        with self.assertRaises(SkipItem):          # нет чекаута → lint_fix SkipItem
            fix_pipeline_one(ctx, self.env.services.gitlab.open_mrs()[0])
        self.assertEqual(called["coder"], 0, "линт не должен звать кодер")


class TestTask(PipelineBase):
    def test_work_step_judges_before_mr(self):
        from orchestrator_mvp.agents.task import work_step
        ctx = self.env.ctx_factory("t", dry_run=True)
        step = {"repo": "adas/software/local_map_builder", "title": "x",
                "action": "derive unusable flag"}
        r = work_step(ctx, step)
        self.assertEqual(r["opened"], False)             # dry: MR не открыт
        self.assertIn("lane.cpp", r["files"])
        self.assertGreaterEqual(r["judge_steps"], 1)     # судья смотрел код инструментом


class TestBacklogProtocol(PipelineBase):
    """orc-backlog как шина для task: open → ack → done (fix-comments по autofix не emit'ит)."""

    def test_task_consumes_open_item(self):
        import orchestrator_mvp.agents.task as tk
        from orchestrator_mvp.agents import backlog
        jira = self.env.services.jira
        backlog.emit(jira, "ADAS-52486", "adas/mw/adcu/adcu_soc_sw",
                     "ldw!29#t1", "проверка включённости LMB")
        _w = tk.work
        self.addCleanup(lambda: setattr(tk, "work", _w))
        tk.work = lambda ctx, repo, task, origin, ticket="": "adas/mw/adcu/adcu_soc_sw!1"
        ctx = self.env.ctx_factory("t", dry_run=False)
        worked = tk._work_backlog(ctx, {"id": "ADAS-52486"})
        self.assertEqual(worked, 1)
        bodies = [b for k, b in jira.commented if k == "ADAS-52486"]
        self.assertTrue(any("status: in-progress" in b for b in bodies))   # ② ack
        self.assertTrue(any("status: done" in b and "adcu_soc_sw!1" in b   # ③ done+result
                            for b in bodies))


if __name__ == "__main__":
    unittest.main()
