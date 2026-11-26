"""jira_close: все MR задачи смержены → комментарий и «Готово» (задача демона) / вопрос «закрыть?» (руками)."""

import json
import unittest
from types import SimpleNamespace

from orchestrator.agents.care.tickets import close as C
from orchestrator.agents.inbox import mm as MM
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.services import FakeGitlab, FakeJira


def _mr(proj, iid, state, title="ADAS-7: правка"):
    return {
        "id": f"{proj}!{iid}",
        "project": proj,
        "iid": iid,
        "state": state,
        "title": title,
        "web_url": f"https://gl/{proj}/-/merge_requests/{iid}",
    }


class Ask:
    def __init__(self, text="OK"):
        self.text, self.prompts = text, []

    def ask(self, prompt, **kw):
        self.prompts.append(prompt)
        return self.text


class TestJiraClose(unittest.TestCase):
    def setUp(self):
        self.ledger = Ledger(":memory:")
        self.jira = FakeJira([{"id": "ADAS-7", "title": "Линии из LocalMap", "description": "LDW и DA"}])
        self.gl = FakeGitlab([])
        self.ask = Ask()
        self.review = False

    def _ctx(self, **st):
        services = SimpleNamespace(jira=self.jira, gitlab=self.gl, opencode=self.ask)
        return Context(
            Settings({"jira_close": {"mrs_cache_s": 0, **st}, "task_review": {"enabled": self.review}}),
            services,
            self.ledger,
            Logger(quiet=True),
            dry_run=False,
            run_id="r1",
        )

    def _plan(self, *repos):
        self.ledger.set_state(
            "task.ADAS-7.plan",
            json.dumps(
                {
                    "type": "feature",
                    "deliverable": "LDW принимает линии из LocalMap",
                    "steps": [{"n": i, "repo": r} for i, r in enumerate(repos, 1)],
                }
            ),
        )

    def test_daemon_task_waits_for_all_planned_repos(self):
        self._plan("a/ldw", "a/nav", "a/adcu")
        self.gl.ticket_mrs = {"ADAS-7": [_mr("a/ldw", 1, "merged"), _mr("a/nav", 2, "opened")]}
        ctx = self._ctx()
        out = C.one(ctx, "ADAS-7")
        self.assertFalse(out["ready"])
        self.assertEqual(self.jira.transitions, [])
        self.assertIn("смержено 1 из 3", ctx.reports[-1])
        self.assertIn("adcu (MR нет)", ctx.reports[-1])
        n = len(ctx.reports)
        C.one(ctx, "ADAS-7")  # тот же набор — прогресс не повторяется
        self.assertEqual(len(ctx.reports), n)

    def test_daemon_task_closes_with_comment(self):
        self._plan("a/ldw", "a/nav")
        self.gl.ticket_mrs = {
            "ADAS-7": [_mr("a/ldw", 1, "merged"), _mr("a/nav", 2, "merged"), _mr("a/nav", 3, "closed")]
        }
        ctx = self._ctx(status="Готово")
        out = C.one(ctx, "ADAS-7")
        self.assertTrue(out["closed"])
        self.assertEqual(self.jira.transitions, [("ADAS-7", "Готово")])
        body = self.jira.commented[-1][1]
        self.assertIn("LDW принимает линии из LocalMap", body)
        self.assertIn("[ldw!1|https://gl/a/ldw/-/merge_requests/1] — правка", body)
        self.assertNotIn("nav!3", body)
        self.assertIn("закрываю задачу", body)
        self.assertTrue(self.ledger.done("jira_close", "ADAS-7"))
        self.assertEqual(C.select(ctx, None), [])  # закрытый джобой — больше не берём

    def test_manual_task_asks_once_with_hint(self):
        self.gl.ticket_mrs = {"ADAS-7": [_mr("a/ldw", 1, "merged")]}
        self.ask.text = "не видно MR по DA"
        ctx = self._ctx()
        out = C.one(ctx, "ADAS-7")
        self.assertTrue(out["asked"])
        self.assertEqual(self.jira.transitions, [])
        self.assertIn("`закрой ADAS-7`", ctx.reports[-1])
        self.assertIn("не видно MR по DA", ctx.reports[-1])
        self.assertIn("LDW и DA", self.ask.prompts[0])
        C.one(ctx, "ADAS-7")
        self.assertEqual(len(self.ask.prompts), 1)  # спросили раз на набор MR

    def test_manual_task_closes_itself_after_clean_task_review(self):
        # 21.11: «автоматически закрывать, если MR смержены» — ревью задачи сверило набор MR с тикетом
        from orchestrator.agents.care.tickets import task_review
        from orchestrator.services import units

        mrs = [_mr("a/ldw", 1, "merged")]
        self.gl.ticket_mrs = {"ADAS-7": mrs}
        self.review = True
        ctx = self._ctx()
        units.put(self.ledger, "ADAS-7", "review", {"sig": task_review.signature(mrs), "done": True, "summary": "ок"})
        out = C.one(ctx, "ADAS-7")
        self.assertTrue(out.get("closed"), out)
        self.assertEqual(len(self.jira.transitions), 1)
        self.assertTrue(any("закрыта" in r for r in ctx.reports))

    def test_no_merged_mr_is_silent(self):
        self.gl.ticket_mrs = {"ADAS-7": [_mr("a/ldw", 1, "opened")]}
        ctx = self._ctx()
        self.assertIsNone(C.one(ctx, "ADAS-7"))
        self.assertEqual(ctx.reports, [])

    def test_close_command(self):
        self.assertEqual(MM.CLOSE_CMD.match("закрой adas-7").group(1), "adas-7")
        self.assertIsNone(MM.CLOSE_CMD.match("почему не закрыли ADAS-7?"))
        self.gl.ticket_mrs = {"ADAS-7": [_mr("a/ldw", 1, "merged"), _mr("a/nav", 2, "opened")]}
        self.assertIn("не закрываю", C.close_by_command(self._ctx(), "ADAS-7"))
        self.gl.ticket_mrs["ADAS-7"][1]["state"] = "merged"
        self.assertIn("закрыта (Готово)", C.close_by_command(self._ctx(), "ADAS-7"))
        self.assertEqual(self.jira.transitions, [("ADAS-7", "Готово")])


if __name__ == "__main__":
    unittest.main()
