"""Снимок промптов: всё, что уходит модели в юзкейсах inbox/task, побайтно как до реструктуризации.

Реструктуризация (docs/inbox_restructure_plan.md) меняет устройство кода, а не поведение модели: на каждом
этапе тексты промптов на одних и тех же входах обязаны совпасть с tests/snapshots/*.txt.
Обновить снимки (только осознанно, при правке промпта): ORC_UPDATE_SNAPSHOTS=1.
"""

import os
import re
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

from orchestrator.core.context import Context, Logger
from orchestrator.core.ledger import Ledger
from orchestrator.core.settings import Settings
from orchestrator.services import FakeGitlab, FakeJira

SNAP = os.path.join(os.path.dirname(__file__), "snapshots")
T0 = 1794470400.0  # 12.11.2026 — фиксированное время для детерминированных промптов


def _norm(text: str, tmp: str) -> str:
    text = text.replace(os.path.realpath(tmp), "<TMP>").replace(tmp, "<TMP>")
    return re.sub(r"/tmp/[\w.-]+", "<TMP>", text)


class Snap(unittest.TestCase):
    def check(self, name: str, prompts: list[str], tmp: str):
        got = "\n\n=========== ХОД ===========\n\n".join(_norm(p, tmp) for p in prompts)
        path = os.path.join(SNAP, f"{name}.txt")
        if os.environ.get("ORC_UPDATE_SNAPSHOTS") or not os.path.exists(path):
            os.makedirs(SNAP, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(got)
            return
        with open(path, encoding="utf-8") as f:
            self.assertEqual(got, f.read(), f"промпт {name} изменился — реструктуризация не должна менять промпты")


class TestGitlabCommentsPrompts(Snap):
    def test_triage_fix_description(self):
        from orchestrator.agents.inbox import gitlab as GC
        from orchestrator.tests import test_gitlab_comments as TG

        tmp = tempfile.mkdtemp(prefix="snap_")
        os.makedirs(os.path.join(tmp, "var", "traces"))
        ledger = Ledger(os.path.join(tmp, "var", "ledger.sqlite3"))
        ledger.set_state("opencode.session.ADAS-1", "ses_t")
        gl = FakeGitlab([TG._mr()])
        gl.me = lambda: "me"
        oc = TG.DevOpencode()
        ctx = Context(Settings({"workspace": tmp}), SimpleNamespace(opencode=oc, gitlab=gl, jira=None,
                      git=TG.FakeGit(os.path.join(tmp, "lmb"))), ledger, Logger(quiet=True), dry_run=False)
        with mock.patch("orchestrator.agents.work.land_check", return_value=""):
            GC.gitlab_comments_one(ctx, gl.mrs[0])
        self.check("gitlab_comments", [r["prompt"] for r in oc.runs], tmp)


class TestTaskPrompts(Snap):
    def test_analyze_and_implement(self):
        from orchestrator.agents import task as T
        from orchestrator.tests import test_task as TT

        tmp = tempfile.mkdtemp(prefix="snap_")
        os.makedirs(os.path.join(tmp, "var", "traces"))
        plan = {"analysis": "a", "jira_comment": "ответ",
                "steps": [{"repo": "g/lmb", "title": "не прыгать на соседнюю", "action": "гейт",
                           "test": "скачок −2.6→−1.09"}]}
        oc = TT.Oc(plan)
        ctx = Context(Settings({"workspace": tmp, "checkouts": {"g/lmb": os.path.join(tmp, "lmb")}}),
                      SimpleNamespace(opencode=oc, gitlab=FakeGitlab([]), git=None, jira=FakeJira([TT.TICKET])),
                      Ledger(os.path.join(tmp, "var", "ledger.sqlite3")), Logger(quiet=True), dry_run=False)
        with mock.patch.object(T, "_checkout", return_value=("/wt", "orc/ADAS-1", "g/lmb!7")), \
             mock.patch.object(T, "_git", side_effect=lambda wt, *a: " M a.cpp" if a[0] == "status" else "sha"), \
             mock.patch.object(T, "land_check", return_value=""), \
             mock.patch.object(T, "push_branch", return_value=True), mock.patch.object(T, "git_authurl"), \
             mock.patch.object(T, "repo_dir", return_value="lmb"):
            T.task_one(ctx, {"id": "ADAS-1"})
        self.check("task", [r["prompt"] for r in oc.runs], tmp)


class TestJiraCommentsPrompts(Snap):
    def _run(self, items, work, mrs=()):
        from orchestrator.agents.inbox import jira as JC
        from orchestrator.tests import test_jira_comments as TJ

        tmp = tempfile.mkdtemp(prefix="snap_")
        os.makedirs(os.path.join(tmp, "traces"))
        comments = [{"id": "4", "author": "Ivan", "login": "ivan", "at": T0, "body": "почему порог 1 м/с?"},
                    {"id": "5", "author": "Dan", "login": "dan", "at": T0 + 60, "body": "посмотри беги 08_20"},
                    {"id": "6", "author": "Me", "login": "me", "at": T0 + 120, "body": "заметка: бег 08_40"}]
        jira = FakeJira([{"id": "ADAS-1", "title": "Порог", "comments_full": comments}])
        eng = TJ.Eng(items, work=work)
        ctx = Context(Settings({"workspace": tmp, "jira_comments": {"max_age_days": 100000}}),
                      SimpleNamespace(jira=jira, opencode=eng, gitlab=None,
                                      git=SimpleNamespace(prepared_checkout=lambda p, b: SimpleNamespace(
                                          path=os.path.join(tmp, "lmb"), project=p), dirty=lambda p: False)),
                      Ledger(os.path.join(tmp, "l.sqlite3")), Logger(quiet=True), dry_run=False, run_id="r1")
        with mock.patch.object(JC.identity, "login", return_value="me"), \
             mock.patch.object(JC.identity, "jira_url", return_value="https://jira"), \
             mock.patch.object(JC, "open_task_session", return_value=("ses_t", "")), \
             mock.patch.object(JC, "_ticket_mrs", return_value=list(mrs)), \
             mock.patch.object(JC.time, "localtime", side_effect=lambda t: __import__("time").gmtime(t)), \
             mock.patch("orchestrator.agents.work.land", return_value=(False, "")):
            JC.handle_one(ctx, JC.poll(ctx, None)[0])
        return eng.prompts, tmp

    def test_triage_and_work(self):
        mr = {"id": "g/lmb!151", "project": "g/lmb", "branch": "feat", "mine": True, "title": "EKF",
              "web_url": "https://g/lmb/-/merge_requests/151"}
        prompts, tmp = self._run(
            [{"n": 1, "verdict": "answer", "reply": "из ТЗ"}, {"n": 2, "verdict": "work", "task": "беги 08_20"},
             {"n": 3, "verdict": "work", "task": "порог 1.5", "mr": "g/lmb!151"}],
            {"addressed": [{"n": 2, "summary": "s", "result": "r"}]}, mrs=[mr])
        self.check("jira_comments", prompts, tmp)


class TestGitlabChatPrompts(Snap):
    def test_task_chat(self):
        from orchestrator.agents.inbox import gitlab as GCH

        tmp = tempfile.mkdtemp(prefix="snap_")
        os.makedirs(os.path.join(tmp, "traces"))
        seen = []

        class Oc:
            def run(self, prompt, **kw):
                seen.append(prompt)
                return "ответ", "ses_t"

            def dump_session(self, *a):
                return ""

        mr = {"id": "g/lmb!150", "project": "g/lmb", "branch": "fix/ADAS-1", "mine": True, "title": "ADAS-1: x",
              "web_url": "https://g/lmb/-/merge_requests/150", "sha": "s"}
        gl = FakeGitlab([mr])
        ctx = Context(Settings({"workspace": tmp}), SimpleNamespace(opencode=Oc(), gitlab=gl),
                      Ledger(os.path.join(tmp, "l.sqlite3")), Logger(quiet=True), dry_run=False, run_id="r1")
        item = {"mr": mr, "id": "t1", "text": "@qwen почему сегмент пустой?", "last_note_id": "n1",
                "transcript": ["[nik] старая линия уезжает"]}
        with mock.patch.object(GCH, "open_task_session", return_value=("ses_t", "КОНТЕКСТ\n")):
            GCH.chat_one(ctx, item)
        self.check("gitlab_chat", seen, tmp)


class TestChatPrompts(Snap):
    def test_mm(self):
        from orchestrator.agents.inbox import mm as CH

        tmp = tempfile.mkdtemp(prefix="snap_")
        os.makedirs(os.path.join(tmp, "traces"))
        seen = []

        class Oc:
            def run(self, prompt, **kw):
                seen.append(prompt)
                return "ответ", "ses_c"

        mm = SimpleNamespace(reply=lambda *a, **k: None)
        ctx = Context(Settings({"workspace": tmp}), SimpleNamespace(opencode=Oc(), mattermost=mm),
                      Ledger(os.path.join(tmp, "l.sqlite3")), Logger(quiet=True), dry_run=False, run_id="r1")
        msg = {"post_id": "p1", "root_id": "", "channel_id": "c1", "text": "@qwen проанализируй беги ADAS-1"}
        with mock.patch.object(CH, "resolve_ticket", return_value="ADAS-1"):
            CH.handle_one(ctx, msg)
        self.check("chat", seen, tmp)



class TestInboxTicketPrompts(Snap):
    """Новое (этап 5): пересказ треда MM для тикета — ход inbox.ticket_from_thread."""

    def test_ticket_from_thread(self):
        from orchestrator.agents.inbox import mm as MM

        tmp = tempfile.mkdtemp(prefix="snap_")
        os.makedirs(os.path.join(tmp, "traces"))
        seen = []

        class Oc:
            def run_json(self, prompt, **kw):
                seen.append(prompt)
                return {"summary": "s", "description": "d"}, "ses_c"

        ctx = Context(Settings({"workspace": tmp}), SimpleNamespace(opencode=Oc(), jira=FakeJira([])),
                      Ledger(os.path.join(tmp, "l.sqlite3")), Logger(quiet=True), dry_run=True, run_id="r1")
        MM.handle_one(ctx, {"post_id": "p1", "root_id": "r0", "channel_id": "c1",
                            "text": "@qwen оформи задачей: гейт скачка полосы"})
        self.check("inbox_ticket", seen, tmp)

if __name__ == "__main__":
    unittest.main()
