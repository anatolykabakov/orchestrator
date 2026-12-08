"""Снимок промптов: всё, что уходит модели в юзкейсах inbox/task, побайтно как до реструктуризации.

Реструктуризация (docs/archive/inbox_restructure_plan.md) меняет устройство кода, а не поведение модели: на каждом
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
from orchestrator.services import FakeGitlab, FakeJira, FakeMattermost
from orchestrator.tests._task_patch import patch_task
from orchestrator.tests._mm_patch import patch_mm
from orchestrator.services.engines.base import EngineBase

SNAP = os.path.join(os.path.dirname(__file__), "snapshots")
T0 = 1794470400.0  # 12.11.2026 — фиксированное время для детерминированных промптов


def _norm(text: str, tmp: str) -> str:
    text = text.replace(os.path.realpath(tmp), "<TMP>").replace(tmp, "<TMP>")
    return re.sub(r"/tmp/[\w.-]+", "<TMP>", text)


class Snap(unittest.TestCase):
    def check(self, name: str, prompts: list[str], tmp: str):
        got = "\n\n=========== ХОД ===========\n\n".join(_norm(p, tmp) for p in prompts)
        path = os.path.join(SNAP, f"{name}.txt")
        if os.environ.get("ORC_UPDATE_SNAPSHOTS"):
            os.makedirs(SNAP, exist_ok=True)
            with open(path, "w", encoding="utf-8") as f:
                f.write(got)
            return
        # 27.11 (ревью): снимка нет — провал, а не тихая запись (удалённый снимок перезаписывался зелёным тестом)
        self.assertTrue(os.path.exists(path), f"снимка {name} нет — ORC_UPDATE_SNAPSHOTS=1, чтобы записать осознанно")
        with open(path, encoding="utf-8") as f:
            self.assertEqual(got, f.read(), f"промпт {name} изменился — реструктуризация не должна менять промпты")


class TestGitlabCommentsPrompts(Snap):
    def test_triage_fix_description(self):
        from orchestrator.agents.inbox.gitlab.one import gitlab_comments_one
        from orchestrator.tests import test_gitlab_comments as TG

        tmp = tempfile.mkdtemp(prefix="snap_")
        os.makedirs(os.path.join(tmp, "var", "traces"))
        ledger = Ledger(os.path.join(tmp, "var", "ledger.sqlite3"))
        ledger.set_state("opencode.session.ADAS-1", "ses_t")
        gl = FakeGitlab([TG._mr()])
        gl.me = lambda: "me"
        oc = TG.DevOpencode()
        ctx = Context(
            Settings({"workspace": tmp, "builds": {"g/lmb": "true"}}),
            SimpleNamespace(
                engine=oc,
                gitlab=gl,
                jira=FakeJira([]),
                git=TG.FakeGit(os.path.join(tmp, "lmb")),
                runbooks=SimpleNamespace(item=lambda n: ("", "", "", "")),
            ),
            ledger,
            Logger(quiet=True),
            dry_run=False,
        )
        with mock.patch("orchestrator.agents.work.land_check", return_value=""):
            gitlab_comments_one(ctx, gl.mrs[0])
        self.check("gitlab_comments", [r["prompt"] for r in oc.runs], tmp)


class TestTaskPrompts(Snap):
    def test_analyze_and_implement(self):
        from orchestrator.agents import task as T
        from orchestrator.agents import work as W
        from orchestrator.tests import test_task as TT

        tmp = tempfile.mkdtemp(prefix="snap_")
        os.makedirs(os.path.join(tmp, "var", "traces"))
        plan = {
            "analysis": "a",
            "jira_comment": "ответ",
            "steps": [
                {"repo": "g/lmb", "title": "не прыгать на соседнюю", "action": "гейт", "test": "скачок −2.6→−1.09"}
            ],
        }
        oc = TT.Oc(plan)
        ctx = Context(
            Settings({"workspace": tmp, "checkouts": {"g/lmb": os.path.join(tmp, "lmb")}}),
            SimpleNamespace(engine=oc, gitlab=FakeGitlab([]), git=None, jira=FakeJira([TT.TICKET])),
            Ledger(os.path.join(tmp, "var", "ledger.sqlite3")),
            Logger(quiet=True),
            dry_run=False,
        )
        with (
            patch_task("_checkout", return_value=("/wt", "orc/ADAS-1", "g/lmb!7")),
            patch_task("_git", side_effect=lambda wt, *a: " M a.cpp" if a[0] == "status" else "sha"),
            patch_task("land_check", return_value=""),
            mock.patch.object(W, "push_branch", return_value=True),
            mock.patch.object(W, "git_authurl"),
            mock.patch.object(W, "_git", side_effect=lambda wt, *a: "sha"),
            patch_task("repo_dir", return_value="lmb"),
        ):
            T.task_one(ctx, {"id": "ADAS-1"})
        self.check("task", [r["prompt"] for r in oc.runs], tmp)


class TestJiraCommentsPrompts(Snap):
    def _run(self, items, work, mrs=()):
        from orchestrator.agents.inbox import jira as JC
        from orchestrator.agents.inbox import queue as Q
        from orchestrator.tests import test_jira_comments as TJ

        tmp = tempfile.mkdtemp(prefix="snap_")
        os.makedirs(os.path.join(tmp, "traces"))
        comments = [
            {"id": "4", "author": "Ivan", "login": "ivan", "at": T0, "body": "почему порог 1 м/с?"},
            {"id": "5", "author": "Dan", "login": "dan", "at": T0 + 60, "body": "посмотри беги 08_20"},
            {"id": "6", "author": "Me", "login": "me", "at": T0 + 120, "body": "заметка: бег 08_40"},
        ]
        jira = FakeJira([{"id": "ADAS-1", "title": "Порог", "comments_full": comments}])
        eng = TJ.Eng(items, work=work)
        ctx = Context(
            Settings({"workspace": tmp, "jira_comments": {"max_age_days": 100000}}),
            SimpleNamespace(
                jira=jira,
                engine=eng,
                gitlab=FakeGitlab([]),
                git=SimpleNamespace(
                    prepared_checkout=lambda p, b: SimpleNamespace(path=os.path.join(tmp, "lmb"), project=p),
                    dirty=lambda p: False,
                    fetch_ref=lambda wt, b: "",
                ),
            ),
            Ledger(os.path.join(tmp, "l.sqlite3")),
            Logger(quiet=True),
            dry_run=False,
            run_id="r1",
        )
        with (
            mock.patch.object(JC.identity, "login", return_value="me"),
            mock.patch.object(JC.identity, "jira_url", return_value="https://jira"),
            mock.patch.object(JC, "open_task_session", return_value=("ses_t", "")),
            mock.patch("orchestrator.agents.inbox.act.open_task_session", return_value=("ses_t", "")),
            mock.patch.object(JC, "_ticket_mrs", return_value=list(mrs)),
            mock.patch.object(JC.time, "localtime", side_effect=lambda t: __import__("time").gmtime(t)),
            mock.patch("orchestrator.agents.work.land", return_value=(False, "")),
        ):
            JC.handle_one(ctx, JC.poll(ctx, None)[0])
            for row in ctx.ledger.work_claim(10):  # work — через очередь (джоба work)
                Q.run_one(ctx, row)
        return eng.prompts, tmp

    def test_triage_and_work(self):
        mr = {
            "id": "g/lmb!151",
            "project": "g/lmb",
            "branch": "feat",
            "mine": True,
            "title": "EKF",
            "web_url": "https://g/lmb/-/merge_requests/151",
        }
        prompts, tmp = self._run(
            [
                {"n": 1, "verdict": "answer", "reply": "из ТЗ"},
                {"n": 2, "verdict": "work", "task": "беги 08_20"},
                {"n": 3, "verdict": "work", "task": "порог 1.5", "mr": "g/lmb!151"},
            ],
            {"addressed": [{"n": 2, "summary": "s", "result": "r"}]},
            mrs=[mr],
        )
        self.check("jira_comments", prompts, tmp)


class TestGitlabChatPrompts(Snap):
    def test_task_chat(self):
        from orchestrator.agents.inbox import gitlab_chat as GCH

        tmp = tempfile.mkdtemp(prefix="snap_")
        os.makedirs(os.path.join(tmp, "traces"))
        seen = []

        class Oc(EngineBase):
            def run(self, prompt, **kw):
                seen.append(prompt)
                return "ответ", "ses_t"

            def dump_session(self, *a):
                return ""

        mr = {
            "id": "g/lmb!150",
            "project": "g/lmb",
            "branch": "fix/ADAS-1",
            "mine": True,
            "title": "ADAS-1: x",
            "web_url": "https://g/lmb/-/merge_requests/150",
            "sha": "s",
        }
        gl = FakeGitlab([mr])
        ctx = Context(
            Settings({"workspace": tmp}),
            SimpleNamespace(engine=Oc(), gitlab=gl),
            Ledger(os.path.join(tmp, "l.sqlite3")),
            Logger(quiet=True),
            dry_run=False,
            run_id="r1",
        )
        item = {
            "mr": mr,
            "id": "t1",
            "text": "@qwen почему сегмент пустой?",
            "last_note_id": "n1",
            "transcript": ["[nik] старая линия уезжает"],
        }
        with mock.patch.object(GCH, "open_task_session", return_value=("ses_t", "КОНТЕКСТ\n")):
            GCH.chat_one(ctx, item)
        self.check("gitlab_chat", seen, tmp)


class TestChatPrompts(Snap):
    def test_mm(self):
        from orchestrator.agents.inbox import mm as CH

        tmp = tempfile.mkdtemp(prefix="snap_")
        os.makedirs(os.path.join(tmp, "traces"))
        seen = []

        class Oc(EngineBase):
            def run(self, prompt, **kw):
                seen.append(prompt)
                return "ответ", "ses_c"

        mm = SimpleNamespace(reply=lambda *a, **k: None)
        ctx = Context(
            Settings({"workspace": tmp}),
            SimpleNamespace(engine=Oc(), mattermost=mm),
            Ledger(os.path.join(tmp, "l.sqlite3")),
            Logger(quiet=True),
            dry_run=False,
            run_id="r1",
        )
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

        class Oc(EngineBase):
            def run(self, prompt, **kw):  # ход чата: модель поняла просьбу завести задачу
                return '```json\n{"actions": [{"ticket": "гейт скачка полосы"}]}\n```', "ses_c"

            def run_json(self, prompt, **kw):
                seen.append(prompt)
                return {"summary": "s", "description": "d"}, "ses_c"

        ctx = Context(
            Settings({"workspace": tmp}),
            SimpleNamespace(engine=Oc(), jira=FakeJira([]), mattermost=FakeMattermost()),
            Ledger(os.path.join(tmp, "l.sqlite3")),
            Logger(quiet=True),
            dry_run=True,
            run_id="r1",
        )
        with patch_mm("resolve_ticket", return_value=""):
            MM.handle_one(
                ctx,
                {
                    "post_id": "p1",
                    "root_id": "r0",
                    "channel_id": "c1",
                    "text": "@qwen оформи задачей: гейт скачка полосы",
                },
            )
        self.check("inbox_ticket", seen, tmp)


# --- этап 7: юзкейсы «сам находит работу» (review, pipeline) и отчёты (digest) -----------------------
_RB = SimpleNamespace(
    usecase_runbooks=SimpleNamespace(item=lambda n: (n, f"РУНБУК ЮЗКЕЙСА {n}", f"/rb/{n}.md")),
    runbooks=SimpleNamespace(item=lambda p: (p, "", "", "runbook-lmb")),
)


class TestReviewPrompts(Snap):
    """mr_review: первое ревью (review → filter) и сопровождение (followup → filter followup)."""

    def _ctx(self, tmp, gl, eng):
        svc = SimpleNamespace(
            gitlab=gl, engine=eng, jira=FakeJira([]), usecase_runbooks=_RB.usecase_runbooks, runbooks=_RB.runbooks
        )
        return Context(
            Settings({"workspace": tmp}),
            svc,
            Ledger(os.path.join(tmp, "l.sqlite3")),
            Logger(quiet=True),
            dry_run=False,
            run_id="r1",
        )

    def _run(self, ctx, tmp, mr_id, delta=None):
        from orchestrator.agents.care.mr.review import diff as D
        from orchestrator.agents.care.mr.review import one as O

        git = lambda wt, *a: SimpleNamespace(stdout="base123456789abc\n" if a[0] == "merge-base" else "", returncode=1)
        with (
            mock.patch.object(O, "ensure_repo", return_value=tmp),
            mock.patch.object(D, "_git", side_effect=git),
            mock.patch.object(D, "delta", return_value=delta or ("none", "")),
        ):
            return O.review_one(ctx, ctx.services.gitlab.get_mr(mr_id))

    def test_first_review(self):
        import json

        from orchestrator.tests import test_review as TR

        tmp = tempfile.mkdtemp(prefix="snap_")
        os.makedirs(os.path.join(tmp, "traces"))
        th = {"id": "t0", "resolved": False, "path": "src/x.cpp", "line": 11, "text": "имя переменной"}
        gl = FakeGitlab([TR.mr(description="Деление в фильтре", threads=[th])])
        eng = TR.Eng(
            run_out="report: деление на ноль в src/x.cpp:12",
            ask_out=json.dumps(
                {
                    "findings": [
                        {"severity": "critical", "file": "src/x.cpp", "line": 12, "comment": "Тут деление на ноль"}
                    ]
                }
            ),
        )
        self._run(self._ctx(tmp, gl, eng), tmp, "g/p!5")
        self.check("mr_review", eng.prompts, tmp)

    def test_followup(self):
        import json

        from orchestrator.tests import test_review as TR

        tmp = tempfile.mkdtemp(prefix="snap_")
        os.makedirs(os.path.join(tmp, "traces"))
        th = {
            "id": "t1",
            "resolved": False,
            "path": "src/x.cpp",
            "line": 12,
            "note_id": "n1",
            "notes": [
                {"author": "me", "body": "деление на ноль", "voice": "ai:review"},
                {"author": "dev", "body": "поправил", "voice": "dev"},
            ],
        }
        gl = FakeGitlab([TR.mr(sha="h2", my_threads=[th], pipeline={"status": "success", "sha": "h2"})])
        eng = TR.Eng(
            run_out=json.dumps(
                {
                    "threads": [{"id": "t1", "verdict": "resolved"}],
                    "findings": [{"severity": "critical", "file": "src/x.cpp", "line": 11, "comment": "переполнение"}],
                }
            ),
            ask_out='{"findings": []}',
        )
        ctx = self._ctx(tmp, gl, eng)
        ctx.ledger.set_state("review.state.g/p!5", json.dumps({"head": "h1", "comments": 1}))
        self._run(ctx, tmp, "g/p!5", delta=("commits", "Коммиты после прошлого ревью (h1..h2):\n+int c = b;"))
        self.check("mr_review_followup", eng.prompts, tmp)


class _FPGit:
    """git демона для fix_pipeline: записывает коммиты/пуши/слияния (порядок — поведение посадки)."""

    def __init__(self, path):
        self.ops, self.path = [], path

    def prepared_checkout(self, project, branch):
        return SimpleNamespace(path=self.path, project=project, branch=branch, remote_sha="rem0")

    def commit_all(self, wt, msg):
        self.ops.append(("commit", msg))
        return ["src/a.cpp"]

    def push_with_lease(self, wt, branch):
        self.ops.append(("push", branch))
        return True

    def rev_parse(self, path, ref):
        return "head1234567890"

    def dirty(self, path):
        return True  # кодер правил

    def _git(self, path, *a):
        self.ops.append(("git", *a))
        return SimpleNamespace(stdout="base1234567890ab\n", returncode=0)

    def merge_start(self, wt, tsha):
        self.ops.append(("merge_start", tsha))
        return True, ["src/a.cpp"], ["src/old.cpp"], [], ""

    def conflict_markers(self, wt, files):
        return []

    def merge_finish(self, wt, msg, remove=()):
        self.ops.append(("merge_finish", msg, tuple(remove)))

    def merge_abort(self, wt):
        self.ops.append(("merge_abort",))


class _FPEng(EngineBase):
    name = "opencode"

    def __init__(self, final):
        self.final, self.prompts = final, []

    def run(self, prompt, **kw):
        self.prompts.append(prompt)
        return self.final, kw.get("resume") or "ses_new"

    def session_exists(self, sid, cwd):
        return sid == "ses_t"

    def dump_session(self, *a):
        return ""


class TestFixPipelinePrompts(Snap):
    """fix_pipeline: ход починки CI (тёплая сессия задачи с дельтой) и слияние target (холодный старт)."""

    def _setup(self, final):
        import subprocess

        tmp = tempfile.mkdtemp(prefix="snap_")
        os.makedirs(os.path.join(tmp, "var", "traces"))
        repo = os.path.join(tmp, "lmb")
        subprocess.run(["git", "init", "-q", repo], check=True)
        mr = {
            "id": "g/lmb!150",
            "project": "g/lmb",
            "branch": "fix/ADAS-1",
            "mine": True,
            "title": "ADAS-1: x",
            "target": "master",
            "sha": "newsha123456",
            "web_url": "https://g/lmb/-/merge_requests/150",
            "ci": {"status": "failed", "trace": "src/a.cpp:10: error: 'x' was not declared in this scope"},
        }
        gl = FakeGitlab([mr])
        git, eng = _FPGit(repo), _FPEng(final)
        ctx = Context(
            Settings({"workspace": tmp}),
            SimpleNamespace(
                gitlab=gl,
                git=git,
                engine=eng,
                jira=None,
                usecase_runbooks=_RB.usecase_runbooks,
                runbooks=_RB.runbooks,
            ),
            Ledger(os.path.join(tmp, "var", "ledger.sqlite3")),
            Logger(quiet=True),
            dry_run=False,
            run_id="r1",
        )
        return tmp, gl, git, eng, ctx

    def test_code_fix(self):
        from orchestrator.agents.care.mr.pipeline import code_fix as FP

        tmp, gl, git, eng, ctx = self._setup("cause: не объявлена x\nfix: объявил")
        ctx.ledger.set_state("opencode.session.ADAS-1", "ses_t")
        ctx.ledger.set_state("task.ADAS-1.seen.g/lmb!150", "oldsha000000")
        with mock.patch.object(FP.work, "land_check", return_value="") as gate:  # гейт — общий (work.land)
            out = FP.code_fix(ctx, gl.get_mr("g/lmb!150"))
        self.check("fix_pipeline_code", eng.prompts, tmp)
        self.assertEqual(git.ops, [("commit", "fix: не объявлена x"), ("push", "fix/ADAS-1")])
        gate.assert_called_once()
        self.assertEqual((out.pushed, out.status), (True, "code-fix"))
        self.assertEqual(ctx.ledger.get_state("task.ADAS-1.seen.g/lmb!150"), "head1234567890")

    def test_merge_resolve(self):
        from orchestrator.agents.care.mr.pipeline import merge as FP

        tmp, gl, git, eng, ctx = self._setup("=== context ===\nконтекст\nготово")
        mr = gl.get_mr("g/lmb!150")
        wt = git.prepared_checkout(mr["project"], mr["branch"])
        with (
            mock.patch.object(FP, "build_ok", return_value=True),
            mock.patch.object(FP, "discard"),
            mock.patch.object(FP, "build_configured", return_value=True),
        ):
            ok, note = FP.merge_resolve(ctx, mr, wt, "master", "tsha1234567890", "конфликт не в lockfile")
        self.check("fix_pipeline_merge", eng.prompts, tmp)
        self.assertEqual((ok, note), (True, "merge master: готово"))
        self.assertEqual(
            git.ops,
            [
                ("git", "merge-base", "HEAD", "tsha1234567890"),
                ("merge_start", "tsha1234567890"),
                ("git", "log", "--oneline", "--no-merges", "-n", "30", "base1234567890ab..tsha1234567890"),
                ("git", "diff", "--name-only", "base1234567890ab", "HEAD"),
                ("merge_finish", "Merge branch 'master' into fix/ADAS-1", ("src/old.cpp",)),
                ("git", "branch", "-f", "orc/merge-150", "HEAD"),
                ("push", "fix/ADAS-1"),
                ("merge_abort",),
            ],
        )

    def test_merge_attempt_marked_after_not_before(self):
        """Метка попытки — после неё: оборванная перезапуском (сборка убита) не блокирует повтор на 4 ч."""
        from orchestrator.agents.care.mr.pipeline import merge as FP

        tmp, gl, git, eng, ctx = self._setup("готово")
        mr = gl.get_mr("g/lmb!150")
        tag = f"{mr['id']}@{mr.get('sha', '')[:12]}+tsha12345678"
        seen = []

        def attempt(*a):
            seen.append(ctx.ledger.age("fp_merge", tag))
            return True, "ok"

        with mock.patch.object(FP, "_merge_attempt", side_effect=attempt):
            FP.merge_resolve(ctx, mr, None, "master", "tsha1234567890", "")
        self.assertEqual(seen, [None])  # во время попытки метки нет
        self.assertIsNotNone(ctx.ledger.age("fp_merge", tag))
        ok, note = FP.merge_resolve(ctx, mr, None, "master", "tsha1234567890", "")
        self.assertIn("уже пробовали", note)

    def test_merge_red_build_gets_one_repair_turn(self):
        """navigation!254: текст слился, verify красный (смысловой конфликт) — один ход кодера с ошибками
        сборки и коммитами target, коммит правки, verify снова зелёный → пуш слияния вместе с правкой."""
        from orchestrator.agents.care.mr.pipeline import merge as FP

        tmp, gl, git, eng, ctx = self._setup("cause: AW-нода слала сырой DaDebug, dev перевёл топик на POD")
        mr = gl.get_mr("g/lmb!150")
        wt = git.prepared_checkout(mr["project"], mr["branch"])
        with (
            mock.patch.object(FP, "build_ok", return_value=False),
            mock.patch.object(FP, "land_check", return_value=""),  # правка после слияния — общий гейт
            mock.patch.object(FP, "discard"),
            mock.patch.object(FP, "build_configured", return_value=True),
            mock.patch.object(
                FP, "last_build_log", return_value="t.cpp:469: Failure\nnothing was published on /x/DaDebug"
            ),
        ):
            ok, note = FP.merge_resolve(ctx, mr, wt, "master", "tsha1234567890", "")
        self.check("fix_pipeline_merge_fix", [p for p in eng.prompts if "Слияние master в" in p], tmp)
        self.assertTrue(ok, note)
        self.assertIn("после слияния починил: AW-нода слала сырой DaDebug", note)
        self.assertIn(
            ("commit", "fix: после слияния master — AW-нода слала сырой DaDebug, dev перевёл топик на POD"), git.ops
        )
        self.assertEqual(git.ops[-2], ("push", "fix/ADAS-1"))

    def test_merge_repair_that_does_not_help_is_not_pushed(self):
        from orchestrator.agents.care.mr.pipeline import merge as FP

        tmp, gl, git, eng, ctx = self._setup("cause: что-то")
        mr = gl.get_mr("g/lmb!150")
        wt = git.prepared_checkout(mr["project"], mr["branch"])
        with (
            mock.patch.object(FP, "build_ok", return_value=False),
            mock.patch.object(FP, "land_check", return_value="сборка красная"),
            mock.patch.object(FP, "discard"),
            mock.patch.object(FP, "build_configured", return_value=True),
            mock.patch.object(FP, "last_build_log", return_value="err"),
        ):
            ok, note = FP.merge_resolve(ctx, mr, wt, "master", "tsha1234567890", "")
        self.assertFalse(ok)
        self.assertIn("правка кодера не помогла", note)
        self.assertNotIn(("push", "fix/ADAS-1"), git.ops)


class TestDigestPrompts(Snap):
    """digest: статус-ход в форке сессии задачи (с дельтой второго MR) и батч остальных."""

    def test_session_fork_and_batch(self):
        from orchestrator.agents.reports import digest as D
        from orchestrator.tests import test_digest as TD

        tmp = tempfile.mkdtemp(prefix="snap_")
        os.makedirs(os.path.join(tmp, "var", "traces"))
        ledger = Ledger(os.path.join(tmp, "var", "ledger.sqlite3"))
        ledger.set_state("opencode.session.ADAS-1", "ses_task")
        ledger.set_state("task.ADAS-1.digest_at", str(T0))
        ledger.set_state("task.ADAS-1.seen.g/ldw!7", "old00000")
        oc = TD.StatusOpencode()
        mr1 = {"id": "g/lmb!150", "project": "g/lmb", "branch": "fix/ADAS-1", "mine": True, "sha": "s1"}
        mr2 = {"id": "g/ldw!7", "project": "g/ldw", "branch": "fix/ADAS-1", "mine": True, "sha": "s2"}
        sig = {"title": "Draft: ADAS-1: x", "bucket": "draft", "ci": "none", "wait_me": 0, "wait_rev": {"nik": 2}}
        units = [
            {
                "kind": "ticket",
                "key": "ADAS-1",
                "title": "J3",
                "status": "In Progress",
                "bucket": "draft",
                "mrs": [{**sig, "id": mr1["id"], "mr": mr1}, {**sig, "id": mr2["id"], "mr": mr2}],
            },
            {
                "kind": "ticket",
                "key": "ADAS-2",
                "title": "Need info",
                "status": "Need Info",
                "mrs": [],
                "bucket": "no_mr",
            },
        ]
        ctx = Context(
            Settings({"workspace": tmp}),
            SimpleNamespace(engine=oc, gitlab=FakeGitlab([]), jira=FakeJira([]), mattermost=FakeMattermost()),
            ledger,
            Logger(quiet=True),
            dry_run=True,
            run_id="r",
        )
        tz = os.environ.get("TZ")
        os.environ["TZ"] = "UTC"
        __import__("time").tzset()
        try:
            D.narrate(ctx, units)
        finally:
            if tz is None:
                os.environ.pop("TZ", None)
            else:
                os.environ["TZ"] = tz
            __import__("time").tzset()
        self.check("digest", [r["prompt"] for r in oc.runs] + oc.asks, tmp)


if __name__ == "__main__":
    unittest.main()
