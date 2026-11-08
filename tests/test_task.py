"""task: анализ → правка по шагам → MR → ответ в тикет; без шагов — только ответ в тикет."""

import os
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.agents import task as T
from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.services import FakeGitlab, FakeJira

TICKET = {
    "id": "ADAS-1",
    "summary": "DA departed lane",
    "status": "Need Info",
    "description": "{panel}пусто{panel}",
    "comments": [{"author": "Анастасия", "body": "LMB подменяет правую линию (−2.6 → −1.09 м)"}],
}


class Oc:
    """analyze → plan; implement → done. Записывает промпты и агентов."""

    def __init__(self, plan, done=True):
        self.plan, self.done, self.runs = plan, done, []

    def run_json(self, prompt, *, cwd, agent=None, resume="", **_):
        self.runs.append({"prompt": prompt, "agent": agent, "resume": resume})
        if agent == "orc-dev":
            return ({"done": True, "summary": "сделал"} if self.done else {"done": False, "reason": "нет"}), resume
        return self.plan, "ses_new"

    def dump_session(self, *a):
        return ""


class TestTask(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="task_")
        os.makedirs(os.path.join(tmp, "var", "traces"))
        self.ledger = Ledger(os.path.join(tmp, "var", "ledger.sqlite3"))
        self.settings = Settings({"workspace": tmp, "checkouts": {"g/lmb": os.path.join(tmp, "lmb")}})

    def _ctx(self, oc, dry=False):
        jira = FakeJira([TICKET])
        services = SimpleNamespace(opencode=oc, gitlab=FakeGitlab([]), git=None, jira=jira)
        return Context(self.settings, services, self.ledger, Logger(quiet=True), dry_run=dry), jira

    def test_analysis_without_steps_only_comments(self):
        oc = Oc({"analysis": "скачок правой границы", "steps": [], "needs": "входы J3 на 10:30:29",
                 "jira_comment": "Цепочка: LMB → DA; DA-часть — ADAS-51629."})
        ctx, jira = self._ctx(oc)
        out = T.task_one(ctx, {"id": "ADAS-1"})
        self.assertEqual((out["steps"], out["opened"]), (0, 0))
        self.assertEqual([r["agent"] for r in oc.runs], ["orc-reader"])  # кодер не звался
        self.assertIn("LMB подменяет правую линию", oc.runs[0]["prompt"])  # комментарии в промпте
        self.assertIn("Анастасия", oc.runs[0]["prompt"])
        self.assertEqual(jira.commented, [("ADAS-1", "Цепочка: LMB → DA; DA-часть — ADAS-51629.")])
        self.assertEqual(self.ledger.get_state("opencode.session.ADAS-1"), "ses_new")

    def test_dry_posts_nothing_and_keeps_ledger(self):
        oc = Oc({"analysis": "a", "steps": [], "needs": "", "jira_comment": "ответ"})
        ctx, jira = self._ctx(oc, dry=True)
        T.task_one(ctx, {"id": "ADAS-1"})
        self.assertEqual(jira.commented, [])
        self.assertIsNone(self.ledger.get_state("opencode.session.ADAS-1"))

    def test_step_goes_to_coder_in_same_session_with_title(self):
        plan = {"analysis": "a", "jira_comment": "ответ",
                "steps": [{"repo": "g/lmb", "title": "не прыгать на соседнюю", "action": "гейт",
                           "test": "скачок −2.6→−1.09"}]}
        oc = Oc(plan)
        ctx, jira = self._ctx(oc)
        with mock.patch.object(T, "_checkout", return_value=("/wt", "orc/ADAS-1", "g/lmb!7")), \
             mock.patch.object(T, "_git", side_effect=lambda wt, *a: " M a.cpp" if a[0] == "status" else "sha"), \
             mock.patch.object(T, "precommit_fix"), mock.patch.object(T, "build_ok", return_value=True), \
             mock.patch.object(T, "push_branch", return_value=True), mock.patch.object(T, "git_authurl"), \
             mock.patch.object(T, "repo_dir", return_value="lmb"):
            out = T.task_one(ctx, {"id": "ADAS-1"})
        dev = oc.runs[1]
        self.assertEqual((dev["agent"], dev["resume"]), ("orc-dev", "ses_new"))
        self.assertIn("не прыгать на соседнюю: гейт", dev["prompt"])
        self.assertIn("Тест: скачок −2.6→−1.09", dev["prompt"])
        self.assertEqual(out["opened"], 1)
        self.assertIn("- g/lmb!7 — не прыгать на соседнюю", jira.commented[0][1])

    def test_step_not_done_is_reported_not_pushed(self):
        plan = {"analysis": "a", "jira_comment": "",
                "steps": [{"repo": "g/lmb", "title": "t", "action": "x", "test": ""}]}
        ctx, jira = self._ctx(Oc(plan, done=False))
        with mock.patch.object(T, "_checkout", return_value=("/wt", "b", "")), \
             mock.patch.object(T, "_git", return_value=""), mock.patch.object(T, "repo_dir", return_value="lmb"), \
             mock.patch.object(T, "push_branch") as push:
            out = T.task_one(ctx, {"id": "ADAS-1"})
        push.assert_not_called()
        self.assertTrue(out["details"][0]["status"].startswith("не сделан: нет"))
        self.assertEqual(jira.commented, [])  # пустой ответ модели — в тикет ничего


class TestTaskPipeline(unittest.TestCase):
    """select → Filter(не разобранные) → Limit → task_one → report; дедуп по состоянию тикета."""

    def setUp(self):
        tmp = tempfile.mkdtemp(prefix="taskp_")
        os.makedirs(os.path.join(tmp, "var", "traces"))
        self.ledger = Ledger(os.path.join(tmp, "var", "ledger.sqlite3"))
        self.tmp = tmp

    def _run(self, settings, jira):
        from orchestrator.core import registry
        from orchestrator.runtime import Runner

        oc = Oc({"analysis": "a", "steps": [], "needs": "", "jira_comment": "ответ"})
        services = SimpleNamespace(opencode=oc, gitlab=FakeGitlab([]), git=None, jira=jira)
        st = Settings({"workspace": self.tmp, **settings})
        runner = Runner(
            lambda run_id, dry: Context(st, services, self.ledger, Logger(quiet=True), dry_run=dry, run_id=run_id),
            self.ledger,
        )
        return runner.run(registry.resolve("task"), value=None, dry_run=False, job="task").value, oc

    def test_explicit_ticket_runs_and_is_marked(self):
        jira = FakeJira([{**TICKET, "assignee": "Я"}])
        out, oc = self._run({"task": {"tickets": "ADAS-1"}}, jira)
        self.assertEqual(out["tickets"], 1)
        self.assertEqual(len(jira.commented), 1)
        tk = {**jira.issue("ADAS-1")}
        self.assertTrue(self.ledger.done("task_seen", T._seen_key(tk)))

    def test_signature_ignores_own_comments_tracks_others(self):
        base = {**TICKET, "key": "ADAS-1", "assignee": "Я"}
        own = {**base, "comments": base["comments"] + [{"author": "Я", "body": "мой ответ"}]}
        other = {**base, "comments": base["comments"] + [{"author": "Софья", "body": "срок?"}]}
        self.assertEqual(T._signature(base), T._signature(own))  # свой ответ — не новое состояние
        self.assertNotEqual(T._signature(base), T._signature(other))


if __name__ == "__main__":
    unittest.main()
